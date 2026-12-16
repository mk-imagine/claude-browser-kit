#!/usr/bin/env python3
"""Tests for the playwright-cli shim, its SessionEnd hook, and the skill rewrite in playwright-cli-sync.

    python3 tests/test_playwright_cli.py

The shim and hook run against a fake `docker` on PATH that records every call and keeps container, image and
network state in a temporary directory, so no Docker is needed. The rewrite runs on a small synthetic upstream skill
that carries every passage it edits. Stdlib only, host Python 3.9, and git.
"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
SHIM = REPO / "bin/playwright-cli"
HOOK = REPO / "hooks/playwright-session-end"
GUARD = REPO / "hooks/playwright-guard"
SYNC = REPO / "tools/playwright-cli-sync"
DIGEST = "ghcr.io/mk-imagine/playwright-cli@sha256:" + "ab" * 32
PROXY_DIGEST = "ghcr.io/mk-imagine/playwright-egress@sha256:" + "ef" * 32
KPXC_DIGEST = "ghcr.io/mk-imagine/playwright-kpxc@sha256:" + "0f" * 32
SID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
DO_NOT_INSTALL = "Do not install Playwright or a browser on the host; report this to the user."
L = "dev.mk-imagine.pw"

FAKE_DOCKER = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["FAKE_DOCKER"])
args = sys.argv[1:]
with open(state / "calls.jsonl", "a") as f:
    f.write(json.dumps(args) + "\n")
def has(*p): return state.joinpath(*p).exists()
def touch(*p, text=""):
    state.joinpath(*p).parent.mkdir(parents=True, exist_ok=True); state.joinpath(*p).write_text(text)
def key(s): return s.replace("/", "_").replace(":", "_").replace("@", "_")
def opt(name): return args[args.index(name) + 1]
def label_sid(): return opt("--filter").rsplit("=", 1)[1]
cmd = args[0]
if cmd == "info":
    sys.exit(1 if has("info_fails") else 0)
if cmd == "inspect":                       # docker inspect -f {{.State.Running}} NAME...
    missing = False
    for name in args[args.index("-f") + 2:]:
        if has("running", name):
            print("true")
        else:
            print(f"Error: No such object: {name}", file=sys.stderr); missing = True
    sys.exit(1 if missing else 0)
if cmd == "image" and args[1] == "inspect":
    ref = args[-1]
    if not has("images", key(ref)):
        sys.exit(1)
    if "-f" in args:
        print(state.joinpath("images", key(ref)).read_text())
    sys.exit(0)
if cmd == "network":                       # a network's file holds {"icc": ..., "internal": ...}
    sub = args[1]
    if sub == "inspect":
        if not has("networks", args[-1]):
            sys.exit(1)
        if "-f" in args:
            net = json.loads(state.joinpath("networks", args[-1]).read_text())
            print(net["internal"] if ".Internal" in opt("-f") else net["icc"])
        sys.exit(0)
    if sub == "create":
        touch("networks", args[-1], text=json.dumps({
            "icc": "false" if "com.docker.network.bridge.enable_icc=false" in args else "<no value>",
            "internal": "true" if "--internal" in args else "false"}))
        sys.exit(0)
    if sub == "prune":
        sys.exit(0)
    if sub == "ls":
        if has("network_ls_fails"):
            sys.exit(1)
        if has("netlabels", label_sid()):
            print(state.joinpath("netlabels", label_sid()).read_text(), end="")
        sys.exit(0)
    if sub == "rm":
        sys.exit(0)
if cmd == "run":
    name = opt("--name")
    mode = state.joinpath("run_mode").read_text() if has("run_mode") else "ok"
    if mode == "fail" or (mode == "fail-proxy" and name.endswith("-proxy")):
        print("docker: boom", file=sys.stderr); sys.exit(125)
    touch("running", name)
    if mode == "lose-race":                # another shim created it first
        print(f'docker: Error response from daemon: Conflict. The container name "/{name}" is already in use.',
              file=sys.stderr)
        sys.exit(125)
    print("c0ffee"); sys.exit(0)
if cmd == "exec":
    env = {}
    i = 1
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-e":
            k, _, v = args[i + 1].partition("=")
            if "=" in args[i + 1]: env[k] = v
            elif k in os.environ: env[k] = os.environ[k]
            i += 2
        elif args[i] == "-w":
            env["<workdir>"] = args[i + 1]; i += 2
        else:
            i += 1
    container, argv = args[i], args[i + 1:]
    if argv[:2] == ["pw-egress", "set-ports"]:
        if has("set_ports_fails"):
            print("pw-egress: ports must be numbers from 1 to 65535 separated by spaces: 'x'", file=sys.stderr)
            sys.exit(2)
        touch("ports", container, text=argv[2]); sys.exit(0)
    print(json.dumps({"container": container, "argv": argv, "env": env}))
    sys.exit(0)
if cmd == "ps":
    if has("ps_fails"):
        sys.exit(1)
    if has("labels", label_sid()):
        print(state.joinpath("labels", label_sid()).read_text(), end="")
    sys.exit(0)
if cmd == "rm":
    if has("rm_fails"):                    # e.g. a container that exited between ps and rm
        print("rm output"); print("Error: No such container", file=sys.stderr); sys.exit(1)
    sys.exit(0)
print("fake docker: unexpected call " + json.dumps(args), file=sys.stderr)
sys.exit(99)
"""


class Fake:
    """A scratch layout: tools/bin/playwright-cli + tools/playwright-cli/image.lock, a fake docker, and a project."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.base = base
        self.state = base / "docker-state"
        self.state.mkdir()
        (self.state / "calls.jsonl").write_text("")
        fakebin = base / "fakebin"
        fakebin.mkdir()
        docker = fakebin / "docker"
        docker.write_text(FAKE_DOCKER.replace("{python}", sys.executable))
        docker.chmod(0o755)
        self.shim = base / "tools/bin/playwright-cli"
        self.shim.parent.mkdir(parents=True)
        shutil.copy2(SHIM, self.shim)
        self.lock = base / "tools/playwright-cli/image.lock"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text(f"# comment\nbrowser={DIGEST}\nproxy={PROXY_DIGEST}\n")
        self.home = base / "home"
        self.home.mkdir()
        self.project = base / "home/proj"
        (self.project / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(self.home), "FAKE_DOCKER": str(self.state),
                    "CLAUDE_CODE_SESSION_ID": SID, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.add_image(DIGEST, "2099-01-01T00:00:00.123456789Z")
        self.add_image(PROXY_DIGEST, "2099-01-01T00:00:00Z")
        self.add_network("pw-egress")

    def close(self):
        self.tmp.cleanup()

    def add_image(self, ref, created):
        p = self.state / "images" / ref.replace("/", "_").replace(":", "_").replace("@", "_")
        p.parent.mkdir(exist_ok=True)
        p.write_text(created)

    def add_network(self, name, icc="false", internal="false"):
        (self.state / "networks").mkdir(exist_ok=True)
        (self.state / "networks" / name).write_text(json.dumps({"icc": icc, "internal": internal}))

    def set(self, name, text=""):
        (self.state / name).write_text(text)

    def stop(self, name):
        (self.state / "running" / name).unlink()

    def calls(self, cmd=None):
        calls = [json.loads(line) for line in (self.state / "calls.jsonl").read_text().splitlines()]
        return [c for c in calls if cmd is None or c[0] == cmd]

    def clear_calls(self):
        (self.state / "calls.jsonl").write_text("")

    def shim_run(self, *args, cwd=None, env=None):
        e = dict(self.env, **(env or {}))
        e = {k: v for k, v in e.items() if v is not None}
        return subprocess.run([str(self.shim), *args], cwd=str(cwd or self.project), env=e,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def name_for(self, root):
        h = subprocess.run(["shasum", "-a", "256"], input=str(root), stdout=subprocess.PIPE,
                           universal_newlines=True, check=True).stdout[:8]
        return f"pw-{SID}-{h}"


class Shim(unittest.TestCase):
    def setUp(self):
        self.f = Fake()
        self.addCleanup(self.f.close)
        self.name = self.f.name_for(self.f.project)

    def assert_refused(self, p, message):
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn(message, p.stderr)
        self.assertIn(DO_NOT_INSTALL, p.stderr)
        self.assertEqual(self.f.calls("run") + self.f.calls("exec"), [])

    def pw_exec_calls(self):
        return [c for c in self.f.calls("exec") if "pw-exec" in c]

    def set_ports_calls(self):
        return [c for c in self.f.calls("exec") if "pw-egress" in c]

    def test_first_call_starts_the_network_proxy_and_browser(self):
        p = self.f.shim_run("open", "https://example.com")
        self.assertEqual(p.returncode, 0, p.stderr)
        root, name = self.f.project, self.name
        out = f"{root}/.playwright-cli/{SID}"
        session = ["--label", f"{L}.session={SID}", "--label", f"{L}.root={root}"]
        self.assertIn(["network", "create", "--internal", *session, "--label", f"{L}.role=net", f"{name}-net"],
                      self.f.calls("network"))
        proxy, browser = self.f.calls("run")
        # Keep both in step with the "Smoke test under the shim's container flags" steps of dev-infra's
        # build-playwright-egress.yml and build-playwright-cli.yml, which test the images under these flags.
        self.assertEqual(proxy, [
            "run", "-d", "--rm", "--init", "--name", f"{name}-proxy", *session,
            "--label", f"{L}.role=proxy",
            "--network", f"{name}-net", "--network", "pw-egress",
            "--cap-drop=ALL", "--security-opt", "no-new-privileges",
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "--memory", "256m", "--pids-limit", "256",
            "-e", f"PW_BROWSER_HOST={name}",
            "--pull", "never", PROXY_DIGEST])
        self.assertEqual(browser, [
            "run", "-d", "--rm", "--init", "--name", name, *session,
            "--label", f"{L}.role=browser",
            "--network", f"{name}-net",
            "--cap-drop=ALL", "--cap-add=SETUID", "--cap-add=SETGID",
            "--security-opt", "no-new-privileges",
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g",
            "--tmpfs", "/home/devuser:rw,nosuid,nodev,mode=1777,size=512m",
            "--memory", "4g", "--pids-limit", "2048",
            "-v", f"{out}:{out}",
            "-e", f"PLAYWRIGHT_MCP_OUTPUT_DIR={out}",
            "-e", f"PLAYWRIGHT_MCP_PROXY_SERVER=http://{name}-proxy:3128",
            "-e", "PW_IDLE_TIMEOUT", "-e", "PW_IDLE_INTERVAL",
            "--pull", "never", DIGEST])
        self.assertTrue(pathlib.Path(out).is_dir())
        self.assertEqual(self.set_ports_calls(), [])
        self.assertEqual(json.loads(p.stdout), {"container": name, "argv": ["pw-exec", "open", "https://example.com"],
                                                "env": {"<workdir>": out}})

    def test_stale_networks_of_other_sessions_are_pruned(self):
        self.f.shim_run("open")
        self.assertIn(["network", "prune", "-f", "--filter", f"label={L}.role=net",
                       "--filter", f"label!={L}.session={SID}", "--filter", "until=1h"], self.f.calls("network"))

    def test_running_containers_are_reused(self):
        self.f.shim_run("open")
        self.f.clear_calls()
        p = self.f.shim_run("snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[0] for c in self.f.calls()], ["info", "inspect", "exec"])

    def test_a_missing_proxy_is_restarted_alone(self):
        self.f.shim_run("open")
        self.f.stop(f"{self.name}-proxy")
        self.f.clear_calls()
        p = self.f.shim_run("snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[c.index("--name") + 1] for c in self.f.calls("run")], [f"{self.name}-proxy"])

    def test_a_missing_browser_is_restarted_alone(self):
        self.f.shim_run("open")
        self.f.stop(self.name)
        self.f.clear_calls()
        p = self.f.shim_run("snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[c.index("--name") + 1] for c in self.f.calls("run")], [self.name])

    def test_host_ports_are_set_in_the_proxy_before_the_command(self):
        p = self.f.shim_run("--pw-host-ports=5173,3000", "open", "http://host.docker.internal:5173")
        self.assertEqual(p.returncode, 0, p.stderr)
        execs = self.f.calls("exec")
        self.assertEqual(execs[0], ["exec", f"{self.name}-proxy", "pw-egress", "set-ports", "5173 3000"])
        self.assertIn("pw-exec", execs[1])
        # The option is the wrapper's: the CLI never sees it.
        self.assertEqual(json.loads(p.stdout)["argv"], ["pw-exec", "open", "http://host.docker.internal:5173"])

    def test_empty_host_ports_close_them(self):
        self.f.shim_run("--pw-host-ports=5173", "open")
        self.f.shim_run("--pw-host-ports=", "open")
        self.assertEqual([c[-1] for c in self.set_ports_calls()], ["5173", ""])

    def test_unset_host_ports_leave_them_alone(self):
        self.f.shim_run("--pw-host-ports=5173", "open")
        self.f.shim_run("snapshot")
        self.assertEqual(len(self.set_ports_calls()), 1)

    def test_bad_host_ports_are_refused_before_the_command(self):
        self.f.set("set_ports_fails")
        p = self.f.shim_run("--pw-host-ports=x", "open")
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not open --pw-host-ports=x on the host: ports must be numbers", p.stderr)
        self.assertIn(DO_NOT_INSTALL, p.stderr)
        self.assertEqual(self.pw_exec_calls(), [])

    def test_arguments_reach_the_cli_unchanged(self):
        args = ["fill", "e12", "it's a \"quoted\" $HOME `x` value", "", "--submit", "-s=a b"]
        p = self.f.shim_run(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["argv"], ["pw-exec", *args])

    def test_named_session_is_passed_through(self):
        p = self.f.shim_run("open", env={"PLAYWRIGHT_CLI_SESSION": "sub-agent-1"})
        self.assertEqual(json.loads(p.stdout)["env"].get("PLAYWRIGHT_CLI_SESSION"), "sub-agent-1")
        p = self.f.shim_run("open")
        self.assertNotIn("PLAYWRIGHT_CLI_SESSION", json.loads(p.stdout)["env"])

    def test_root_is_the_git_toplevel(self):
        p = self.f.shim_run("open", cwd=self.f.project / "sub")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["container"], self.name)

    def test_root_outside_git_is_the_directory(self):
        plain = self.f.home / "plain"
        plain.mkdir()
        p = self.f.shim_run("open", cwd=plain)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["container"], self.f.name_for(plain))
        self.assertTrue((plain / ".playwright-cli" / SID).is_dir())

    def test_two_projects_get_their_own_network_proxy_and_browser(self):
        other = self.f.home / "other"
        other.mkdir()
        a = json.loads(self.f.shim_run("open").stdout)["container"]
        b = json.loads(self.f.shim_run("open", cwd=other).stdout)["container"]
        self.assertNotEqual(a, b)
        self.assertEqual(sorted(c[c.index("--name") + 1] for c in self.f.calls("run")),
                         sorted([a, f"{a}-proxy", b, f"{b}-proxy"]))
        self.assertTrue((self.f.state / "networks" / f"{a}-net").exists())
        self.assertTrue((self.f.state / "networks" / f"{b}-net").exists())

    def test_an_agent_gets_its_own_network_proxy_browser_and_output_directory(self):
        p = self.f.shim_run("--pw-agent=ab12cd34", "open", "https://example.com")
        self.assertEqual(p.returncode, 0, p.stderr)
        root, name = self.f.project, f"{self.name}-ab12cd34"
        out, main_out = f"{root}/.playwright-cli/{SID}-ab12cd34", f"{root}/.playwright-cli/{SID}"
        agent_runs = self.f.calls("run")
        self.assertEqual([c[c.index("--name") + 1] for c in agent_runs], [f"{name}-proxy", name])
        self.assertTrue((self.f.state / "networks" / f"{name}-net").exists())
        self.assertEqual(json.loads(p.stdout), {"container": name, "argv": ["pw-exec", "open", "https://example.com"],
                                                "env": {"<workdir>": out}})
        self.assertTrue(pathlib.Path(out).is_dir())
        self.assertFalse(pathlib.Path(main_out).exists(), "the session's own output directory must not be made")
        # The session's own browser starts separately, with the same flags and labels (the SessionEnd hook removes
        # both by the session label) and nothing of the agent's.
        self.f.clear_calls()
        p = self.f.shim_run("snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["container"], self.name)
        swap = lambda args: [a.replace(name, self.name).replace(out, main_out) for a in args]
        self.assertEqual([swap(c) for c in agent_runs], self.f.calls("run"))
        self.assertTrue(all(name not in a for c in self.f.calls() for a in c), self.f.calls())

    def test_an_agents_running_containers_are_reused(self):
        self.f.shim_run("--pw-agent=ab12cd34", "open")
        self.f.clear_calls()
        p = self.f.shim_run("--pw-agent=ab12cd34", "snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[0] for c in self.f.calls()], ["info", "inspect", "exec"])
        self.assertEqual(json.loads(p.stdout)["container"], f"{self.name}-ab12cd34")

    def test_an_empty_agent_is_refused(self):
        # Never the session's own browser, which may be signed in to a site.
        self.assert_refused(self.f.shim_run("--pw-agent=", "open"), "--pw-agent= needs 1 to 8")
        self.assertEqual(self.f.calls("run") + self.f.calls("exec"), [])

    def test_the_old_variables_are_ignored(self):
        # Set in front of the command they would run it sandboxed, without Docker; the shim no longer reads them.
        p = self.f.shim_run("open", env={"PW_AGENT": "ab12cd34", "PW_HOST_PORTS": "22"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["container"], self.name)
        self.assertEqual(self.set_ports_calls(), [])

    def test_only_leading_options_are_the_wrappers(self):
        self.assert_refused(self.f.shim_run("--pw-agents=x", "open"), "unknown option --pw-agents=x")
        p = self.f.shim_run("type", "--pw-agent=x")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual((out["container"], out["argv"]), (self.name, ["pw-exec", "type", "--pw-agent=x"]))

    def test_bad_agent_names_are_refused(self):
        # Over 8 characters, the proxy's name would pass DNS's 63; "proxy" and "net" are the session's own.
        for agent in ("proxy", "net"):
            self.assert_refused(self.f.shim_run(f"--pw-agent={agent}", "open"), "would name this session's own")
        for agent in ("AB12", "a-b", "a_b", "a.b", "../x", "a b", "123456789"):
            self.assert_refused(self.f.shim_run(f"--pw-agent={agent}", "open"), "1 to 8 lowercase letters")
        self.assertEqual(self.f.calls("run") + self.f.calls("exec"), [])

    def test_the_guards_command_for_the_web_browser_agent_runs_in_its_own_container(self):
        hook_input = {"session_id": SID, "hook_event_name": "PreToolUse", "permission_mode": "default",
                      "tool_name": "Bash", "agent_type": "web-browser", "agent_id": "aa26e492f0c1d2e3",
                      "tool_input": {"command": "playwright-cli open 'https://example.com'"}}
        g = subprocess.run([str(GUARD)], input=json.dumps(hook_input), stdout=subprocess.PIPE,
                           universal_newlines=True, check=True)
        command = json.loads(g.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
        # The sandbox exclusion for playwright-cli matches only a call that starts with it.
        self.assertEqual(command.split(" ", 1)[0], "playwright-cli")
        env = dict(self.f.env, PATH=f"{self.f.shim.parent}:{self.f.env['PATH']}")
        p = subprocess.run(["sh", "-c", command], cwd=str(self.f.project), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["container"], f"{self.name}-aa26e492")
        self.assertEqual(json.loads(p.stdout)["argv"], ["pw-exec", "-s=web-aa26e492", "open", "https://example.com"])

    def hold(self, text="t0k3n\npid=1\n", sid=SID, state=None):
        """playwright-login's marker: a sign-in holds the session's browser."""
        m = pathlib.Path(state or self.f.home / ".local/state") / "playwright-login/active" / sid
        m.parent.mkdir(parents=True, exist_ok=True)
        m.write_text(text)
        return m

    def assert_held(self, p):
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("a sign-in holds this session's browser", p.stderr)
        self.assertIn("run playwright-login --scrub", p.stderr)
        self.assertEqual(self.f.calls(), [])   # not even docker info

    def test_a_sign_in_holds_the_sessions_browser_for_its_own_calls(self):
        self.hold()
        self.assert_held(self.f.shim_run("snapshot"))
        self.assert_held(self.f.shim_run("--raw", "eval", "1", env={"PW_LOGIN_TOKEN": "wrong"}))
        p = self.f.shim_run("snapshot", env={"PW_LOGIN_TOKEN": "t0k3n"})
        self.assertEqual(p.returncode, 0, p.stderr)
        out = f"{self.f.project}/.playwright-cli/{SID}"
        self.assertEqual(json.loads(p.stdout), {"container": self.name, "argv": ["pw-exec", "snapshot"],
                                                "env": {"<workdir>": out}})   # the token goes no further

    def test_an_empty_or_unreadable_marker_holds_it_too(self):
        m = self.hold(text="")
        self.assert_held(self.f.shim_run("snapshot", env={"PW_LOGIN_TOKEN": ""}))
        m.unlink()
        m.mkdir()
        self.assert_held(self.f.shim_run("snapshot"))

    def test_an_agents_browser_is_never_held(self):
        self.hold()
        p = self.f.shim_run("--pw-agent=ab12cd34", "snapshot")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_another_sessions_marker_does_not_hold_this_one(self):
        self.hold(sid="1111-2222")
        self.assertEqual(self.f.shim_run("snapshot").returncode, 0)

    def test_the_marker_is_under_xdg_state_home_when_set(self):
        state = self.f.base / "xdg-state"
        self.hold(state=state)
        self.assert_held(self.f.shim_run("snapshot", env={"XDG_STATE_HOME": str(state)}))

    def test_home_is_refused(self):
        self.assert_refused(self.f.shim_run("open", cwd=self.f.home), "refusing to use")

    def test_filesystem_root_is_refused(self):
        self.assert_refused(self.f.shim_run("open", cwd="/"), "refusing to use / as the project root")

    def test_no_session_id(self):
        self.assert_refused(self.f.shim_run("open", env={"CLAUDE_CODE_SESSION_ID": None}),
                            "CLAUDE_CODE_SESSION_ID is not set")
        self.assertEqual(self.f.calls(), [])

    def test_bad_session_id(self):
        # "." or ".." would make the mounted output directory .playwright-cli/ or the project itself.
        for sid in ("a/../b", "..", ".", "a.b", "a b"):
            self.assert_refused(self.f.shim_run("open", env={"CLAUDE_CODE_SESSION_ID": sid}), "unexpected characters")
        self.assertEqual(self.f.calls(), [])

    def test_root_with_colon_is_refused(self):
        odd = self.f.home / "a:b"
        odd.mkdir()
        self.assert_refused(self.f.shim_run("open", cwd=odd), "contains ':'")

    def test_no_lock(self):
        self.f.lock.unlink()
        self.assert_refused(self.f.shim_run("open"), "Ask the user to run playwright-cli-pull")

    def test_lock_must_pin_both_images_by_digest(self):
        for text in (f"{DIGEST}\n",                                         # the one-image lock before the proxy
                     f"browser={DIGEST}\n",
                     f"proxy={PROXY_DIGEST}\n",
                     f"browser=ghcr.io/mk-imagine/playwright-cli:latest\nproxy={PROXY_DIGEST}\n",
                     f"browser={DIGEST}\nproxy=ghcr.io/mk-imagine/playwright-egress:latest\n"):
            self.f.lock.write_text(text)
            self.assert_refused(self.f.shim_run("open"), "does not pin both images")

    def test_lock_written_by_sync_is_read(self):
        self.f.lock.write_text(load_sync().lock_text("9.9.9", "b:latest", DIGEST, "p:latest", PROXY_DIGEST,
                                                         "k:latest", KPXC_DIGEST))
        p = self.f.shim_run("open")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([c[-1] for c in self.f.calls("run")], [PROXY_DIGEST, DIGEST])

    def test_docker_not_running(self):
        self.f.set("info_fails")
        self.assert_refused(self.f.shim_run("open"), "Docker is not running")

    def test_image_not_pulled(self):
        for what, line in (("browser", "browser=ghcr.io/mk-imagine/playwright-cli@sha256:" + "cd" * 32),
                           ("proxy", "proxy=ghcr.io/mk-imagine/playwright-egress@sha256:" + "cd" * 32)):
            other = f"proxy={PROXY_DIGEST}" if what == "browser" else f"browser={DIGEST}"
            self.f.lock.write_text(f"{line}\n{other}\n")
            self.assert_refused(self.f.shim_run("open"), f"the pinned {what} image is not on this computer")

    def test_old_images_warn_and_run(self):
        self.f.add_image(DIGEST, "2020-01-01T00:00:00.5Z")
        self.f.add_image(PROXY_DIGEST, "2020-01-01T00:00:00Z")
        p = self.f.shim_run("open")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stderr, r"warning: the browser image is \d+ days old")
        self.assertRegex(p.stderr, r"warning: the proxy image is \d+ days old")

    def test_new_images_do_not_warn(self):
        p = self.f.shim_run("open")
        self.assertEqual(p.stderr, "")

    def test_egress_network_is_created_without_container_to_container_traffic(self):
        (self.f.state / "networks" / "pw-egress").unlink()
        p = self.f.shim_run("open")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(["network", "create", "-o", "com.docker.network.bridge.enable_icc=false",
                       "--label", f"{L}.role=egress", "pw-egress"], self.f.calls("network"))

    def test_existing_egress_network_with_container_traffic_is_refused(self):
        for icc in ("true", "", "<no value>"):
            self.f.add_network("pw-egress", icc=icc)
            self.assert_refused(self.f.shim_run("open"), "Ask the user to remove it with: docker network rm pw-egress")

    def test_existing_session_network_that_is_not_internal_is_refused(self):
        self.f.add_network(f"{self.name}-net", icc="true", internal="false")
        self.assert_refused(self.f.shim_run("open"),
                            f"is not internal, so the browser could bypass its proxy. Ask the user to remove it with: "
                            f"docker network rm {self.name}-net")

    def test_losing_the_creation_race_uses_the_winner(self):
        self.f.set("run_mode", "lose-race")
        p = self.f.shim_run("open")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.f.calls("run")), 2)
        self.assertEqual(len(self.f.calls("exec")), 1)

    def test_proxy_that_will_not_start(self):
        self.f.set("run_mode", "fail-proxy")
        p = self.f.shim_run("open")
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not start the proxy container: docker: boom", p.stderr)
        self.assertIn(DO_NOT_INSTALL, p.stderr)
        self.assertEqual([c[c.index("--name") + 1] for c in self.f.calls("run")], [f"{self.name}-proxy"] * 5)
        self.assertEqual(self.f.calls("exec"), [])


class Hook(unittest.TestCase):
    def setUp(self):
        self.f = Fake()
        self.addCleanup(self.f.close)

    def hook(self, stdin):
        return subprocess.run([str(HOOK)], input=stdin, env=self.f.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=10)

    def given(self, containers="", networks=""):
        for d, text in (("labels", containers), ("netlabels", networks)):
            (self.f.state / d).mkdir(exist_ok=True)
            (self.f.state / d / SID).write_text(text)

    def test_removes_the_sessions_containers_then_its_network(self):
        self.given("aaa111\nbbb222\n", "net333\n")
        p = self.hook(json.dumps({"session_id": SID, "reason": "clear"}))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.f.calls(), [
            ["ps", "-aq", "--filter", f"label={L}.session={SID}"],
            ["rm", "-f", "aaa111", "bbb222"],
            ["network", "ls", "-q", "--filter", f"label={L}.session={SID}"],
            ["network", "rm", "net333"]])

    def test_network_without_containers_is_still_removed(self):
        self.given("", "net333\n")
        p = self.hook(json.dumps({"session_id": SID}))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.f.calls("rm"), [])
        self.assertIn(["network", "rm", "net333"], self.f.calls("network"))

    def test_nothing_to_remove(self):
        p = self.hook(json.dumps({"session_id": SID}))
        self.assertEqual(p.returncode, 0)
        self.assertEqual([c[:2] for c in self.f.calls()], [["ps", "-aq"], ["network", "ls"]])

    def test_bad_input_exits_zero_without_docker(self):
        for stdin in ["", "not json", json.dumps({"reason": "exit"}), json.dumps({"session_id": "x y"}),
                      json.dumps({"session_id": ".."})]:
            p = self.hook(stdin)
            self.assertEqual((p.returncode, p.stdout), (0, ""), stdin)
        self.assertEqual(self.f.calls(), [])

    def test_rm_failure_exits_zero_silently_and_still_removes_the_network(self):
        self.given("aaa111\n", "net333\n")
        self.f.set("rm_fails")
        p = self.hook(json.dumps({"session_id": SID}))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.f.calls("rm"), [["rm", "-f", "aaa111"]])
        self.assertIn(["network", "rm", "net333"], self.f.calls("network"))

    def test_the_sessions_sign_in_marker_goes_with_its_browser(self):
        active = self.f.home / ".local/state/playwright-login/active"
        active.mkdir(parents=True)
        for sid in (SID, "1111-2222"):
            (active / sid).write_text("t0k3n\n")
        p = self.hook(json.dumps({"session_id": SID}))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(sorted(f.name for f in active.iterdir()), ["1111-2222"])

    def test_the_marker_stays_when_docker_cannot_list_the_browser(self):
        active = self.f.home / ".local/state/playwright-login/active"
        active.mkdir(parents=True)
        (active / SID).write_text("t0k3n\n")
        self.f.set("ps_fails")
        self.assertEqual(self.hook(json.dumps({"session_id": SID})).returncode, 0)
        self.assertTrue((active / SID).exists())

    def test_docker_failure_exits_zero(self):
        for flag in ("ps_fails", "network_ls_fails"):
            self.f.set(flag)
            p = self.hook(json.dumps({"session_id": SID}))
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))


def load_sync():
    loader = importlib.machinery.SourceFileLoader("playwright_cli_sync", str(SYNC))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


UPSTREAM_SKILL = textwrap.dedent("""\
    ---
    name: playwright-cli
    description: Automate browser interactions, test web pages and work with Playwright tests.
    allowed-tools: Bash(playwright-cli:*) Bash(npx playwright:*)
    ---

    # Browser Automation with playwright-cli

    ## Quick start

    ```bash
    playwright-cli open https://example.com
    ```

    ## Open parameters

    ```bash
    # Connect to the default browser profile of the user via Playwright Extension.
    # Use --extension=msedge for Microsoft Edge.
    # The session name is the title of the tab group; pick a color to tell sessions apart.
    playwright-cli attach --extension=chrome --session=finance --session-color=blue
    playwright-cli -s=finance goto https://example.com
    # Detach and close the tabs of the session, when the user does not need them
    playwright-cli -s=finance detach --close-tabs

    # To connect to a different browser profile, list the browsers and the browser profiles
    # available to attach. Each entry gives the command to attach to it.
    playwright-cli list --all
    playwright-cli attach --cdp="extension://chrome/Profile 1"

    # Connect to a running Chrome or Edge with remote debugging enabled
    playwright-cli attach --cdp=remote-debugging://chrome

    # Launch the dashboard for UI review
    playwright-cli show --annotate

    # Close the browser
    playwright-cli close
    ```

    ## Browser Sessions

    ```bash
    # Close all browsers
    playwright-cli close-all
    # Forcefully kill all browser processes
    playwright-cli kill-all
    ```

    ## Installation

    If global `playwright-cli` command is not available, try a local version via `npx playwright-cli`:

    ```bash
    npm install -g @playwright/cli@latest
    ```

    ## Specific tasks

    * **Running tests** [references/playwright-tests.md](references/playwright-tests.md)
    * **Test generation** [references/test-generation.md](references/test-generation.md)
    * **Tracing** [references/tracing.md](references/tracing.md)
    """)


class Rewrite(unittest.TestCase):
    def setUp(self):
        self.sync = load_sync()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = pathlib.Path(self.tmp.name, "upstream")
        (self.src / "references").mkdir(parents=True)
        (self.src / "SKILL.md").write_text(UPSTREAM_SKILL)
        (self.src / "references/playwright-tests.md").write_text("npx playwright test\n")
        (self.src / "references/test-generation.md").write_text("npm init playwright\n")
        (self.src / "references/tracing.md").write_text("playwright-cli tracing-start\nplaywright-cli open --headed\n")
        (self.src / "references/pr-attachments.md").write_text("- run: npx playwright test\n")
        self.dst = pathlib.Path(self.tmp.name, "out")

    def edit(self, old, new):
        p = self.src / "SKILL.md"
        text = p.read_text()
        self.assertIn(old, text)
        p.write_text(text.replace(old, new))

    def test_rewrite(self):
        self.sync.rewrite(self.src, self.dst, "9.9.9")
        text = (self.dst / "SKILL.md").read_text()
        self.assertTrue(text.startswith(
            "---\n# Generated by playwright-cli-sync from @playwright/cli 9.9.9 (Apache-2.0: see LICENSE and NOTICE). "
            "Change the sync script, not this file.\n"
            "name: playwright-cli\ndescription: >-\n  " + self.sync.DESCRIPTION + "\n"
            "allowed-tools: Bash(playwright-cli:*)\n---\n"))
        self.assertIn(self.sync.TITLE + self.sync.SETUP, text)
        for gone in ("## Installation", "npm install", "playwright-cli close-all", "# Close all browsers",
                     "playwright-cli kill-all", "attach --", "browser profile", "--extension",
                     "Playwright Extension", "tab group", "-s=finance", "detach", "list --all", "available to attach",
                     "remote debugging", "show --annotate", "dashboard", "playwright-tests.md", "test-generation.md",
                     "npx playwright:*"):
            self.assertNotIn(gone, text.replace(self.sync.SETUP, ""))
        for kept in ("## Quick start", "# Close the browser\nplaywright-cli close\n", "## Specific tasks",
                     "references/tracing.md"):
            self.assertIn(kept, text)
        self.assertEqual(sorted(p.name for p in (self.dst / "references").iterdir()),
                         ["pr-attachments.md", "tracing.md"])
        self.assertEqual((self.dst / "references/tracing.md").read_text(), "playwright-cli tracing-start\n")

    def assert_rejects(self, message):
        with self.assertRaises(self.sync.RewriteError) as cm:
            self.sync.rewrite(self.src, self.dst, "9.9.9")
        self.assertIn(message, str(cm.exception))

    def test_installation_section_moved(self):
        self.edit("## Installation", "## Setup")
        self.assert_rejects("expected one section '## Installation'")

    def test_title_changed(self):
        self.edit("# Browser Automation with playwright-cli", "# Playwright CLI")
        self.assert_rejects("title line not found")

    def test_reference_bullet_renamed(self):
        self.edit("(references/test-generation.md)", "(references/codegen.md)")
        self.assert_rejects("expected one task bullet linking test-generation.md")

    def test_new_npx_mention(self):
        self.edit("## Quick start\n", "## Quick start\n\nOr run `npx playwright-cli open`.\n")
        self.assert_rejects("SKILL.md still mentions ['npx']")

    def test_removed_line_reworded(self):
        self.edit("# Connect to the default browser profile of the user", "# Connect to the everyday profile of the user")
        self.assert_rejects("SKILL.md no longer has the lines the rewrite removes: "
                            "['# Connect to the default browser profile of the user']")

    def test_new_extension_mention(self):
        self.edit("## Quick start\n", "## Quick start\n\nOr connect to your browser with `--extension=chrome`.\n")
        self.assert_rejects("SKILL.md still mentions ['--extension']")

    def test_new_close_all_spelling(self):
        self.edit("playwright-cli open https://example.com", "playwright-cli --raw close-all")
        self.assert_rejects("SKILL.md still mentions ['close-all']")

    def test_frontmatter_without_allowed_tools(self):
        self.edit("allowed-tools: Bash(playwright-cli:*) Bash(npx playwright:*)\n", "")
        self.assert_rejects("expected exactly one allowed-tools line")

    def test_reference_with_host_install(self):
        (self.src / "references/tracing.md").write_text("npm install -g @playwright/cli\n")
        self.assert_rejects("references/tracing.md still mentions ['npm install']")

    def test_npx_playwright_only_allowed_in_pr_attachments(self):
        (self.src / "references/tracing.md").write_text("npx playwright show-trace t.zip\n")
        self.assert_rejects("references/tracing.md still mentions ['npx playwright']")

    def test_upstreams_license_and_a_notice_of_the_changes_travel_with_the_skill(self):
        self.sync.rewrite(self.src, self.dst, "9.9.9")
        apache = "                                 Apache License\n                           Version 2.0, January 2004\n"
        self.sync.add_license(self.dst, "9.9.9", apache)
        self.assertEqual((self.dst / "LICENSE").read_text(), apache)
        notice = (self.dst / "NOTICE").read_text()
        for needed in ("@playwright/cli 9.9.9", "Copyright (c) Microsoft Corporation", "Apache License, Version 2.0",
                       "They are modified."):
            self.assertIn(needed, notice)

    def test_a_changed_upstream_license_stops_the_sync(self):
        self.sync.rewrite(self.src, self.dst, "9.9.9")
        with self.assertRaises(self.sync.RewriteError) as cm:
            self.sync.add_license(self.dst, "9.9.9", "MIT License\n")
        self.assertIn("no longer the Apache License 2.0", str(cm.exception))
        self.assertFalse((self.dst / "LICENSE").exists())


if __name__ == "__main__":
    unittest.main()
