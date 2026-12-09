#!/usr/bin/env python3
"""Tests for the playwright-guard PreToolUse hook and the web-browser agent it guards.

    python3 tests/test_playwright_guard.py

Runs the real `playwright-guard` wrapper with hook input on stdin, as Claude Code does, so the shell prefilter and
the fail-closed exit are covered too. Stdlib only, host Python 3.9.
"""
import json
import pathlib
import re
import shlex
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
GUARD = REPO / "hooks/playwright-guard"
AGENT = REPO / "agents/web-browser.md"
AGENT_ID = "aa26e492f0c1d2e3"
NAME = "web-aa26e492"
PREFIX = ["playwright-cli", "--pw-agent=aa26e492", f"-s={NAME}"]


def run(data):
    stdin = data if isinstance(data, str) else json.dumps(data)
    p = subprocess.run([str(GUARD)], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else None
    return p.returncode, out, p.stderr


def bash(cmd, agent=True, mode="auto", **extra):
    data = {"session_id": "0f1e2d3c-4b5a", "hook_event_name": "PreToolUse", "permission_mode": mode,
            "tool_name": "Bash", "tool_input": {"command": cmd, "description": "test"}}
    if agent:
        data.update(agent_type="web-browser", agent_id=AGENT_ID)
    data.update(extra)
    return data


class Agent(unittest.TestCase):
    """Calls from the web-browser agent."""

    def allowed(self, cmd, **kw):
        code, out, err = run(bash(cmd, **kw))
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(out, f"no decision for {cmd!r}")
        self.assertEqual(out["permissionDecision"], "allow", out)
        self.assertEqual(out["updatedInput"]["description"], "test", "other tool_input fields must be kept")
        # Every allowed command runs in the agent's own container (--pw-agent), with the browser named to match. It
        # starts with playwright-cli, with no VAR= prefix, so the user's sandbox exclusion for it applies and the
        # shim can reach Docker.
        command = out["updatedInput"]["command"]
        argv = shlex.split(command)
        self.assertEqual(argv[0], "playwright-cli", command)
        self.assertRegex(argv[1], r"^--pw-agent=[a-z0-9]{1,8}$")
        self.assertEqual(argv[2], f"-s=web-{argv[1][len('--pw-agent='):]}")
        return command

    def test_the_agent_from_a_plugin_is_guarded_the_same(self):
        # A plugin's agent reaches hooks as <plugin>:web-browser, whatever the plugin is named.
        for name in ("browser-kit:web-browser", "a-fork:web-browser"):
            self.allowed("playwright-cli open https://example.com", agent_type=name)
            self.denied("cat ~/.ssh/id_ed25519", "the command must start with playwright-cli", agent_type=name)
        # Other agents are left to Claude Code's usual rules.
        for name in ("web-browser-2", "browser-kit:web-browser-2", "Explore"):
            code, out, _ = run(bash("cat README.md", agent_type=name))
            self.assertEqual((code, out), (0, None), name)

    def denied(self, cmd, why, **kw):
        code, out, err = run(bash(cmd, **kw))
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(out, f"{cmd!r} was let through")
        self.assertEqual(out["permissionDecision"], "deny", out)
        self.assertIn(why, out["permissionDecisionReason"])

    def test_plain_commands_run_in_the_agents_own_browser(self):
        cases = {
            "playwright-cli open 'https://example.com/?a=1&b=2'":
                ["open", "https://example.com/?a=1&b=2"],
            "playwright-cli snapshot": ["snapshot"],
            "playwright-cli --raw eval 'document.body.innerText'": ["--raw", "eval", "document.body.innerText"],
            'playwright-cli eval "el => el.textContent" e5': ["eval", "el => el.textContent", "e5"],
            "playwright-cli eval '`${x}` + $y'": ["eval", "`${x}` + $y"],
            'playwright-cli type "say \\"hi\\"; ok"': ["type", 'say "hi"; ok'],
        }
        for cmd, rest in cases.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(shlex.split(self.allowed(cmd)), PREFIX + rest)

    def test_the_browser_name_is_replaced_not_chosen_by_the_agent(self):
        for cmd in ("playwright-cli -s=default close", "playwright-cli close -s=other",
                    "playwright-cli -s=a -s=b close"):
            with self.subTest(cmd=cmd):
                self.assertEqual(shlex.split(self.allowed(cmd)), PREFIX + ["close"])
        for cmd in ("playwright-cli -s default close", "playwright-cli -sdefault close",
                    "playwright-cli --session=default close", "playwright-cli --session default close"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "leave out -s")

    def test_arguments_after_double_dash_are_kept(self):
        self.assertEqual(shlex.split(self.allowed("playwright-cli type -- -s=literal")),
                         PREFIX + ["type", "--", "-s=literal"])

    def test_glob_and_tilde_reach_the_cli_literally(self):
        # Rebuilt with shlex.join, so the shell cannot expand them into names of files on this computer.
        command = self.allowed("playwright-cli type * ~/x")
        self.assertEqual(shlex.split(command)[3:], ["type", "*", "~/x"])
        self.assertIn("'*'", command)

    def test_every_command_runs_in_the_agents_own_container(self):
        code, out, err = run(bash("playwright-cli open 'https://example.com'"))
        self.assertEqual(out["updatedInput"]["command"],
                         f"playwright-cli --pw-agent=aa26e492 -s={NAME} open https://example.com")

    def test_the_container_name_is_lowercase_letters_and_digits(self):
        # The shim takes only those, at most 8 of them, for --pw-agent.
        self.assertEqual(shlex.split(self.allowed("playwright-cli list", agent_id="AB-12;cd"))[2], "-s=web-ab12cd")
        self.assertEqual(shlex.split(self.allowed("playwright-cli list", agent_id="-;$", session_id=""))[2],
                         "-s=web-agent")

    def test_the_agent_cannot_choose_its_container(self):
        for cmd in ("PW_AGENT= playwright-cli list", "PW_AGENT=0 playwright-cli list",
                    "env PW_AGENT=0 playwright-cli list", "export PW_AGENT=0; playwright-cli list"):
            with self.subTest(cmd=cmd):
                code, out, err = run(bash(cmd))
                self.assertEqual(out["permissionDecision"], "deny", out)
        # Nor pass the shim's own options, which would pick its container or open a host port.
        for cmd in ("playwright-cli --pw-agent=0 list", "playwright-cli --pw-host-ports=22 list",
                    "playwright-cli list --pw-agent=0", "playwright-cli --pw-whatever list"):
            with self.subTest(cmd=cmd):
                self.denied(cmd, "leave out --pw- options")

    def test_the_name_comes_from_the_agent_id_or_the_session(self):
        self.assertIn("-s=web-0f1e2d3c", self.allowed("playwright-cli list", agent_id=None))
        self.assertIn("-s=web-abc", self.allowed("playwright-cli list", agent_id="a;b$c"))

    def test_anything_more_than_one_plain_command_is_denied(self):
        cases = {
            "playwright-cli list && cat ~/.ssh/id_rsa": "unquoted &",
            "playwright-cli list; cat /etc/passwd": "unquoted ;",
            "playwright-cli list | sh": "unquoted |",
            "playwright-cli open x > ~/.bashrc": "unquoted >",
            "playwright-cli open x < /etc/hosts": "unquoted <",
            "playwright-cli open (x)": "unquoted (",
            "playwright-cli open https://example.com/?a=1&b=2": "unquoted &",
            "playwright-cli list\ncat /etc/passwd": "a newline",
            "playwright-cli list \\\ncat": "line continuation",
            'playwright-cli open "$(cat ~/.ssh/id_rsa)"': "inside double quotes",
            'playwright-cli open "`whoami`"': "inside double quotes",
            "playwright-cli open $HOME": "unquoted $",
            "playwright-cli open `whoami`": "unquoted `",
            "playwright-cli open 'x": "not closed",
            "PW_HOST_PORTS=22 playwright-cli list": "must start with playwright-cli",
            "env playwright-cli list": "must start with playwright-cli",
            "cat /etc/passwd": "must start with playwright-cli",
            "": "must start with playwright-cli",
        }
        for cmd, why in cases.items():
            with self.subTest(cmd=cmd):
                self.denied(cmd, why)

    def test_the_guard_holds_in_every_permission_mode(self):
        for mode in ("default", "auto", "acceptEdits", "bypassPermissions", "dontAsk", "plan"):
            with self.subTest(mode=mode):
                self.denied("cat /etc/passwd", "must start with playwright-cli", mode=mode)

    def test_other_tools_are_denied(self):
        code, out, _ = run({"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"},
                            "agent_type": "web-browser", "agent_id": AGENT_ID})
        self.assertEqual((code, out["permissionDecision"]), (0, "deny"))

    def test_other_agents_and_the_main_session_are_left_alone(self):
        for extra in ({"agent_type": "general-purpose", "agent_id": "x1"}, {}):
            with self.subTest(extra=extra):
                code, out, err = run(bash("cat README.md && echo web-browser", agent=False, **extra))
                self.assertEqual((code, out), (0, None), err)


class HostPorts(unittest.TestCase):
    """Calls outside the web-browser agent that would open a host port to the browser."""

    def decision(self, cmd, mode="auto"):
        code, out, err = run(bash(cmd, agent=False, mode=mode))
        self.assertEqual(code, 0, err)
        return out and out["permissionDecision"]

    def test_every_mode_asks_before_a_host_port_opens(self):
        # An allow rule for playwright-cli covers the option, and the auto-mode classifier would approve it.
        for mode in ("default", "auto", "acceptEdits", "bypassPermissions", "dontAsk", "plan"):
            for cmd in ("playwright-cli --pw-host-ports=5173 open http://host.docker.internal:5173",
                        "playwright-cli --pw-host-ports=5173,3000 snapshot",
                        "playwright-cli --pw-host-ports= list",
                        "docker exec pw-x-proxy pw-egress set-ports 22"):
                with self.subTest(mode=mode, cmd=cmd):
                    self.assertEqual(self.decision(cmd, mode=mode), "ask")

    def test_commands_that_only_mention_the_option_are_left_alone(self):
        # The shim ignores the old PW_HOST_PORTS variable, so a command that sets it opens nothing.
        for cmd in ("grep -rn -- --pw-host-ports .", "playwright-cli open https://example.com", "ls",
                    "PW_HOST_PORTS=22 playwright-cli list"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.decision(cmd))


class FailClosed(unittest.TestCase):
    def test_input_the_guard_cannot_read_is_blocked(self):
        code, out, err = run('{"agent_type": "web-browser", "tool_input": ')
        self.assertEqual(code, 2)
        self.assertIsNone(out)
        self.assertIn("playwright-guard failed", err)

    def test_input_with_nothing_to_guard_never_reaches_python(self):
        # Not JSON at all: only the shell prefilter can return 0 here.
        code, out, _ = run("not json; nothing to guard")
        self.assertEqual((code, out), (0, None))


class AgentFile(unittest.TestCase):
    def test_the_agent_has_bash_only(self):
        text = AGENT.read_text()
        front = text.split("---")[1]
        self.assertRegex(front, r"(?m)^name: web-browser$")
        self.assertRegex(front, r"(?m)^tools: Bash$")
        self.assertNotRegex(front, r"(?m)^(permissionMode|disallowedTools|mcpServers|skills):")


if __name__ == "__main__":
    unittest.main(verbosity=1)
