#!/usr/bin/env python3
"""Tests for playwright-login.

    python3 tests/test_playwright_login.py

Everything around the helper is faked, so neither Docker nor KeePassXC is needed:
- a `docker` on PATH plays kpxc-client: it sends one frame meant for KeePassXC, waits for the reply, then
  sends its result in a "relay" frame;
- KEEPASSXC_PROXY points at a fake relay that records every frame it receives, so a test can check that no
  relay frame, and so no password, ever reached it;
- a `playwright-cli` next to the helper (which it calls, as it calls the real shim) plays a login page and
  records every call, so a test can check that the password was never an argument and see what was cleaned up.
  The same page can hold a passkey request, as the browser image's pw-passkey.js holds one, and take an answer
  through passkey-answer.
A fake osascript (PLAYWRIGHT_LOGIN_OSASCRIPT) plays the password dialog: it records its arguments and answers as
told, so a test can check that the page's host reached it only as an argument, never as AppleScript.
Stdlib only, host Python 3.9.
"""
import json
import os
import pathlib
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
HELPER = REPO / "bin/playwright-login"
SECRET = "pa ss/wörd+&=\"1"     # characters that URL, JSON and HTML encode differently
SID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
KPXC = "ghcr.io/mk-imagine/playwright-kpxc@sha256:" + "0f" * 32

FRAMES = r"""
import json, struct, sys
def send(obj, out=sys.stdout.buffer):
    data = json.dumps(obj).encode(); out.write(struct.pack("=I", len(data)) + data); out.flush()
def recv(inp=sys.stdin.buffer):
    hdr = inp.read(4)
    if len(hdr) < 4: return None
    return json.loads(inp.read(struct.unpack("=I", hdr)[0]))
"""

FAKE_DOCKER = r"""#!{python}
import json, os, pathlib, sys
{frames}
state = pathlib.Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]
with open(state / "docker-calls.jsonl", "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["image", "inspect"]:
    sys.exit(0 if (state / "image-present").exists() else 1)
if args[0] != "run":
    sys.exit(2)
client = json.loads((state / "client.json").read_text())
mode = args[args.index("kpxc-client") + 1]
send({{"action": "change-public-keys", "publicKey": "fake"}})
if recv() is None:
    sys.exit(3)
print("kpxc-client: talking to the fake", file=sys.stderr)
if client.get("hang"):   # KeePassXC's dialog left open
    __import__("time").sleep(60)
if "error" in client:   # like kpxc-client: the reason on stderr and in the relay frame
    print("kpxc-client: " + client["error"], file=sys.stderr)
    send({{"relay": "error", "reason": client["error"]}}); sys.exit(1)
if mode == "connect":
    send({{"relay": "connected", "id": "fake-conn", "idKey": "S0VZ" * 11}})
elif mode == "login":
    send({{"relay": "login", "name": "Example", "login": client["login"], "password": client["password"]}})
elif mode == "passkey":
    send({{"relay": "passkey", "credential": client["credential"]}})
if client.get("then_page"):   # the page changed while KeePassXC asked the user
    pf = state / "page.json"; pg = json.loads(pf.read_text()); pg.update(client["then_page"]); pf.write_text(json.dumps(pg))
sys.exit(0)
"""

FAKE_PROXY = r"""#!{python}
import json, os, pathlib, sys
{frames}
log = pathlib.Path(os.environ["FAKE_STATE"]) / "proxy-received.jsonl"
while True:
    frame = recv()
    if frame is None:
        break
    with open(log, "a") as f:
        f.write(json.dumps(frame) + "\n")
    send({{"action": frame.get("action"), "success": "true"}})
"""

# The login page. "after" decides what submitting does: "navigate" leaves the form, "stay" keeps the
# password in the field (until cleared), "stuck" keeps it even when cleared, "url" puts it in the address.
# "signal_on" names one step (fill, fill-secret, submit, snapshot) after which the page sends the helper SIGTERM,
# once, as Claude Code does when a command times out or the user presses Esc. "fill_partly": fill-secret fills the
# field, then fails. "snapshot_fails" (true, or how many times), "href_fails", "tab_close_fails", "close_fails":
# those commands fail, as they can while a page navigates. Targets resolve as the real CLI's do: the helper's
# [data-playwright-login="<mark>"] only while the page holds that "mark", and a snapshot ref (e6, f2e6) only until
# the page changes ("refs_stale"). "depth": how many frames down the field is.
FAKE_CLI = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["FAKE_STATE"])
page = json.loads((state / "page.json").read_text())
args = sys.argv[1:]
stdin = sys.stdin.buffer.read().decode() if args and args[0] in ("fill-secret", "passkey-answer") else ""
marker = pathlib.Path(os.environ["XDG_STATE_HOME"]) / "playwright-login/active" / os.environ["CLAUDE_CODE_SESSION_ID"]
held = marker.read_text().splitlines()[0] if marker.is_file() else None   # the token a sign-in holds the browser by
with open(state / "cli-calls.jsonl", "a") as f:
    f.write(json.dumps({{"args": args, "stdin": stdin, "session": os.environ.get("PLAYWRIGHT_CLI_SESSION"),
                        "token": os.environ.get("PW_LOGIN_TOKEN"), "held": held}}) + "\n")
raw = args[0] == "--raw"
cmd, rest = (args[1], args[2:]) if raw else (args[0], args[1:])
import re
def resolve(target):
    m = re.fullmatch(r'\[data-playwright-login="([0-9a-f]+)"\]', target)
    stale = page.get("refs_stale") and re.fullmatch(r"(f\d+)?e\d+", target)
    if (m and page.get("mark") != m.group(1)) or (not m and stale):
        print("### Error"); print(target + " does not match any elements."); sys.exit(1)
def save(): (state / "page.json").write_text(json.dumps(page))
def maybe_signal(step):
    if page.get("signal_on") == step and not page.get("signaled"):
        page["signaled"] = True; save()
        os.kill(os.getppid(), __import__("signal").SIGTERM)
        __import__("time").sleep(10)   # the helper ends this command when it stops
def blank(): page.update(url="about:blank", title="", value="", fields=0)
def snapshot_file():   # what a real action writes to the output folder
    out = pathlib.Path(os.environ["FAKE_OUTDIR"]); out.mkdir(parents=True, exist_ok=True)
    (out / f"page-{{len(list(out.iterdir()))}}.yml").write_text(f'- textbox "Password": {{page["value"]}}\n',
                                                              encoding="utf-8")
def submit():
    page["submitted"] = True
    if page["after"] == "navigate":
        page.update(url="https://example.com/home", title="Home", value="", fields=0)
    elif page["after"] == "password":
        page.update(url="https://example.com/login/password", title="Password", type="password", fields=1)
    elif page["after"] == "url":
        page["url"] = "https://example.com/?p=" + __import__("urllib.parse").parse.quote_plus(page["value"])
    save()
    maybe_signal("submit")
if cmd == "passkey-answer":
    if not page.get("held") or page.get("gave_up"):   # gave_up: the page stopped waiting while KeePassXC asked
        print(json.dumps("no passkey request is waiting: the page stopped waiting, or never asked")); sys.exit(1)
    page.update(answered=json.loads(stdin), held=None, url="https://example.com/console", title="Console"); save()
    print(json.dumps("answered"))
elif cmd == "fill-secret":
    resolve(args[1])
    if page.get("fill_fails"):
        sys.stderr.buffer.write(("error filling " + stdin.strip()).encode()); sys.exit(1)
    page["value"] = stdin[:-1]; save()
    if page.get("fill_partly"):
        sys.stderr.buffer.write(b"### Error: the page changed while filling"); sys.exit(1)
    maybe_signal("fill-secret")
elif cmd == "fill":
    resolve(rest[0])
    page["user"] = rest[1]; save()
    maybe_signal("fill")
elif cmd == "eval":
    fn = rest[0]
    if len(rest) > 1:
        resolve(rest[1])
    if "__pwPasskey.pending()" in fn:
        print(json.dumps(json.dumps({{"held": page.get("held"), "origin": "/".join(page["url"].split("/")[:3]),
                                     "href": page["url"]}})))
    elif "__pwPasskey.cancel()" in fn:
        page.update(held=None, canceled=True); save()
    elif "type: el.type" in fn:
        marked = re.search(r"setAttribute\('data-playwright-login', '([0-9a-f]+)'\)", fn)
        if marked:
            page["mark"] = marked.group(1); save()
        print(json.dumps(json.dumps({{"type": page["type"], "url": page["url"], "form": page["form"],
                                     "action": page["action"], "depth": page.get("depth", 0),
                                     "mark": page.get("mark")}})))
    elif "requestSubmit" in fn:
        submit()
    elif fn == "location.href":
        if page.get("href_fails"):
            print("### Error: Execution context was destroyed"); sys.exit(1)
        print(json.dumps(page["url"]))
    elif "document.title" in fn:
        print(json.dumps(json.dumps({{"url": page["url"], "title": page["title"], "fields": page["fields"]}})))
elif cmd in ("press", "click"):
    snapshot_file(); submit()
elif cmd == "snapshot":
    if page.get("snapshot_fails"):
        if page["snapshot_fails"] is not True:
            page["snapshot_fails"] -= 1; save()
        print("### Error: Execution context was destroyed, most likely because of a navigation"); sys.exit(1)
    sys.stdout.buffer.write((f'- textbox "Password" [ref=e6]: {{page["value"]}}' if page["fields"]
                             else '- heading "Home"').encode())
    maybe_signal("snapshot")
elif cmd == "run-code":
    if page["after"] != "stuck":
        page["value"] = ""; save()
elif cmd == "tab-close":   # like the real one: a blank page takes its place
    if page.get("tab_close_fails"):
        print("### Error: the tab did not close"); sys.exit(1)
    blank(); page.update(closed=True); save()
elif cmd == "close":
    if page.get("close_fails"):
        print("### Error: the browser did not close"); sys.exit(1)
    blank(); page.update(browser_closed=True); save()
"""

FAKE_OSASCRIPT = r"""#!{python}
import json, os, pathlib, sys
state = pathlib.Path(os.environ["FAKE_STATE"])
with open(state / "osascript-calls.jsonl", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
answer = json.loads((state / "dialog.json").read_text())
if answer.get("then_page"):   # the page changed while the user typed
    pf = state / "page.json"; pg = json.loads(pf.read_text()); pg.update(answer["then_page"]); pf.write_text(json.dumps(pg))
sys.stdout.write(answer.get("stdout", ""))
sys.stderr.write(answer.get("stderr", ""))
sys.exit(answer.get("code", 0))
"""


def make_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.format(python=sys.executable, frames=FRAMES))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Fake:
    """tools/bin/{playwright-login, playwright-cli}, tools/playwright-cli/image.lock, a docker, a relay, a project."""

    def __init__(self, base):
        self.base = base
        self.state = base / "state"
        self.state.mkdir()
        self.helper = base / "tools/bin/playwright-login"
        self.helper.parent.mkdir(parents=True)
        shutil.copy(HELPER, self.helper)
        make_exec(base / "tools/bin/playwright-cli", FAKE_CLI)
        make_exec(base / "fakebin/docker", FAKE_DOCKER)
        make_exec(base / "keepassxc-proxy", FAKE_PROXY)
        make_exec(base / "osascript", FAKE_OSASCRIPT)
        self.dialog(stdout=SECRET + "\n")
        self.lock = base / "tools/playwright-cli/image.lock"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text(f"browser=b@sha256:{'ab' * 32}\nproxy=p@sha256:{'ef' * 32}\nkpxc={KPXC}\n")
        (self.state / "image-present").write_text("")
        self.config = base / "config"
        self.state_home = base / "statehome"
        self.project = base / "project"
        self.project.mkdir()
        self.outdir = self.project.resolve() / ".playwright-cli" / SID
        self.outdir.mkdir(parents=True)
        (self.outdir / "unrelated.png").write_bytes(b"\x89PNG keep me")
        self.connection = self.config / "playwright-login/connection.json"
        self.connection.parent.mkdir(parents=True)
        self.connection.write_text('{"id": "fake-conn", "idKey": "x"}')
        self.client(login="alice", password=SECRET)
        self.page()

    def dialog(self, **kw):
        (self.state / "dialog.json").write_text(json.dumps(kw))

    def source(self, name):
        (self.config / "playwright-login/settings.json").write_text(json.dumps({"source": name}))

    def settings(self):
        return self.config / "playwright-login/settings.json"

    def dialogs(self):
        return self.lines("osascript-calls.jsonl")

    def client(self, **kw):
        (self.state / "client.json").write_text(json.dumps(kw))

    def page(self, **kw):
        page = dict(type="password", url="https://example.com/login", form=True,
                    action="https://example.com/session", after="navigate", value="", title="Sign in", fields=1)
        page.update(kw)
        (self.state / "page.json").write_text(json.dumps(page))

    def env(self, extra=None):
        env = dict(os.environ, PATH=f"{self.base / 'fakebin'}:{os.environ['PATH']}", FAKE_STATE=str(self.state),
                   FAKE_OUTDIR=str(self.outdir), KEEPASSXC_PROXY=str(self.base / "keepassxc-proxy"),
                   PLAYWRIGHT_LOGIN_OSASCRIPT=str(self.base / "osascript"),
                   XDG_CONFIG_HOME=str(self.config), XDG_STATE_HOME=str(self.state_home), CLAUDE_CODE_SESSION_ID=SID,
                   PLAYWRIGHT_LOGIN_SETTLE="2", PLAYWRIGHT_LOGIN_TIMEOUT="30", PLAYWRIGHT_LOGIN_PASSKEY_WAIT="1")
        env.pop("PLAYWRIGHT_CLI_SESSION", None)
        env.update(extra or {})
        return env

    def run(self, *args, env=None):
        p = subprocess.run([sys.executable, str(self.helper), *args], cwd=self.project, env=self.env(env),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
        return p.returncode, p.stdout.decode()

    def start(self, *args):
        return subprocess.Popen([sys.executable, str(self.helper), *args], cwd=self.project, env=self.env(),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def log_file(self):
        return self.state_home / "playwright-login/uses.jsonl"

    def uses(self):
        f = self.log_file()
        return [json.loads(ln) for ln in f.read_text().splitlines()] if f.exists() else []

    def lines(self, name):
        f = self.state / name
        return [json.loads(ln) for ln in f.read_text().splitlines()] if f.exists() else []

    def cli_calls(self):
        return self.lines("cli-calls.jsonl")

    def commands(self):
        return [c["args"][1] if c["args"][0] == "--raw" else c["args"][0] for c in self.cli_calls()]

    def kpxc_runs(self):
        return [c for c in self.lines("docker-calls.jsonl") if c[0] == "run"]

    def page_state(self):
        return json.loads((self.state / "page.json").read_text())

    def marker(self):
        return self.state_home / "playwright-login/active" / SID

    def hold(self, pid, token="t0k3n", browser=""):
        """A marker as a sign-in leaves it when it is killed."""
        self.marker().parent.mkdir(parents=True, exist_ok=True)
        self.marker().write_text(f"{token}\npid={pid}\nbrowser={browser}\nroot={self.project.resolve()}\n"
                                 f"created={time.time()}\n")

    def wait_for_keepassxc(self):
        deadline = time.monotonic() + 30
        while not self.kpxc_runs() and time.monotonic() < deadline:
            time.sleep(0.2)
        time.sleep(0.5)


def dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class Login(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def assertNoSecret(self, out):
        for form in (SECRET, "pa ss", "w%C3%B6rd", "pa+ss", "&quot;"):
            self.assertNotIn(form, out)
        # The relay never forwarded a relay frame, so KeePassXC's side never saw the result.
        self.assertTrue(all("relay" not in fr for fr in self.f.lines("proxy-received.jsonl")))
        # The password was never an argument of a browser command: only fill-secret's stdin carried it.
        for call in self.f.cli_calls():
            self.assertFalse(any("ss/w" in a for a in call["args"]), call)
            if call["stdin"]:
                self.assertEqual(call["args"][0], "fill-secret")

    def test_a_login_that_leaves_the_page(self):
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertNoSecret(out)
        calls = [(c["args"], c["stdin"]) for c in self.f.cli_calls()]
        self.assertIn((["--raw", "fill", "e4", "alice"], ""), calls)
        marked = '[data-playwright-login="%s"]' % self.f.page_state()["mark"]
        self.assertEqual([c for c in calls if c[0][0] == "fill-secret"], [(["fill-secret", marked], SECRET + "\n")])
        self.assertTrue(self.f.page_state()["submitted"])
        self.assertIn("requests", self.f.commands())
        self.assertIn("the page is now https://example.com/home ('Home')", out)
        # The relay passed KeePassXC's frames both ways, and the client was asked for this page's login.
        self.assertEqual([fr["action"] for fr in self.f.lines("proxy-received.jsonl")], ["change-public-keys"])
        run = self.f.kpxc_runs()[0]
        self.assertEqual(run[run.index(KPXC) + 1:], ["kpxc-client", "login", "https://example.com/login"])

    def test_client_runs_without_network_and_reads_the_connection_read_only(self):
        self.f.run()
        run = self.f.kpxc_runs()[0]
        for flag in ("--network", "--read-only", "--cap-drop=ALL", "no-new-privileges", "--pull"):
            self.assertIn(flag, run)
        self.assertEqual(run[run.index("--network") + 1], "none")
        self.assertIn(f"{self.f.connection}:/run/kpxc/connection.json:ro", run)

    def test_a_failed_login_keeps_the_password_until_cleared(self):
        self.f.page(after="stay")
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertNoSecret(out)
        self.assertIn("run-code", self.f.commands())
        self.assertEqual(self.f.page_state()["value"], "")
        self.assertIn("its password fields were cleared", out)
        self.assertIn("a password field is still on the page", out)

    def test_a_page_that_will_not_drop_the_password_is_closed(self):
        self.f.page(after="stuck")
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertNoSecret(out)
        self.assertTrue(self.f.page_state().get("closed"))
        self.assertIn("requests", self.f.commands())

    def test_a_password_in_the_address_closes_the_tab(self):
        self.f.page(after="url")
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertNoSecret(out)
        self.assertTrue(self.f.page_state().get("closed"))
        self.assertIn("page's address", out)

    def test_snapshot_files_holding_the_password_are_deleted(self):
        self.f.page(form=False)   # no form: submitted with Enter, which writes a snapshot file
        rc, out = self.f.run()
        self.assertEqual(rc, 0, out)
        self.assertNoSecret(out)
        self.assertIn("press", self.f.commands())
        self.assertEqual(sorted(p.name for p in self.f.outdir.iterdir()), ["unrelated.png"])
        self.assertIn("deleted 1 file", out)

    def test_submit_button(self):
        rc, out = self.f.run("--submit", "e9")
        self.assertEqual(rc, 0, out)
        self.assertIn(["--raw", "click", "e9"], [c["args"] for c in self.f.cli_calls()])

    def test_a_named_login_is_asked_for(self):
        self.f.run("--as", "bob")
        run = self.f.kpxc_runs()[0]
        self.assertEqual(run[-2:], ["--as", "bob"])

    def test_the_session_reaches_every_browser_command(self):
        rc, out = self.f.run("-s", "alpha")
        self.assertEqual(rc, 0, out)
        sessions = {c["session"] for c in self.f.cli_calls()}
        self.assertEqual(sessions, {"alpha"})

    def test_a_failing_fill_is_reported_redacted(self):
        self.f.page(fill_fails=True)
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertNoSecret(out)
        self.assertIn("filling the password failed: error filling <redacted>", out)
        self.assertIn("requests", self.f.commands())   # cleanup still ran

    def test_refusals_before_keepassxc_is_asked(self):
        for page, why in ((dict(type="text"), "not a password field"),
                          (dict(url="http://example.com/login"), "not https"),
                          (dict(action="http://example.com/session"), "not https")):
            with self.subTest(why=why):
                self.f.page(**page)
                for log in ("docker-calls.jsonl", "cli-calls.jsonl"):
                    (self.f.state / log).unlink(missing_ok=True)
                rc, out = self.f.run()
                self.assertEqual(rc, 1)
                self.assertIn(why, out)
                self.assertEqual(self.f.kpxc_runs(), [])
                self.assertNotIn("fill-secret", self.f.commands())

    def test_a_web_browser_agents_browser_is_never_reached(self):
        # An agent's browser runs in a container only playwright-cli --pw-agent addresses, which reads untrusted pages.
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.f.cli_calls())
        for call in self.f.cli_calls():
            self.assertFalse(any(a.startswith("--pw-") for a in call["args"]), call)

    def test_keepassxc_refusal_is_reported(self):
        self.f.client(error="KeePassXC did not accept the connection: select the database it was made in")
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("select the database it was made in"), 1, out)
        self.assertNotIn("fill-secret", self.f.commands())

    def test_not_connected(self):
        self.f.source("keepassxc")
        self.f.connection.unlink()
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertIn("playwright-login --connect", out)
        self.assertEqual(self.f.kpxc_runs(), [])

    def test_lock_without_the_client(self):
        self.f.lock.write_text(f"browser=b@sha256:{'ab' * 32}\nproxy=p@sha256:{'ef' * 32}\n")
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertIn("playwright-cli-pull", out)

    def test_client_image_not_pulled(self):
        (self.f.state / "image-present").unlink()
        rc, out = self.f.run()
        self.assertEqual(rc, 1)
        self.assertIn("not on this computer", out)


class Interrupted(unittest.TestCase):
    """A run that stops after the password went into the page takes it off the page before it exits."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    assertNoSecret = Login.assertNoSecret

    def interrupt(self, **page):
        self.f.page(**page)
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertIn("requests", self.f.commands())   # the usual cleanup ran too
        return out, self.f.page_state(), self.f.uses()[-1]

    def test_a_signal_after_the_fill_clears_the_password_fields(self):
        out, page, use = self.interrupt(after="stay", signal_on="submit")
        self.assertEqual(page["value"], "")
        self.assertFalse(page.get("closed"))
        self.assertIn("so its password fields were cleared", out)
        self.assertEqual((use["result"], use["cleared"]), ("terminated", "fields"))

    def test_a_signal_during_the_fill_closes_the_tab_at_once(self):
        out, page, use = self.interrupt(signal_on="fill-secret")
        self.assertTrue(page.get("closed"))
        self.assertNotIn("run-code", self.f.commands())   # a fill cut short could land after the clearing
        self.assertIn("so the tab was closed", out)
        self.assertEqual((use["result"], use["cleared"]), ("terminated", "tab closed"))

    def test_a_fill_that_failed_after_filling_is_cleared(self):
        out, page, use = self.interrupt(after="stay", fill_partly=True)
        self.assertEqual(page["value"], "")
        self.assertIn("filling the password failed", out)
        self.assertEqual((use["result"], use["cleared"]), ("stopped", "fields"))

    def test_a_password_that_survives_clearing_closes_the_tab(self):
        out, page, use = self.interrupt(after="stuck", signal_on="submit")
        self.assertTrue(page.get("closed"))
        self.assertEqual(use["cleared"], "tab closed")

    def test_a_page_that_cannot_be_checked_is_closed(self):
        out, page, use = self.interrupt(after="stay", signal_on="submit", snapshot_fails=True)
        self.assertTrue(page.get("closed"))
        self.assertEqual(use["cleared"], "tab closed")

    def test_a_tab_that_will_not_close_closes_the_browser(self):
        out, page, use = self.interrupt(after="stuck", signal_on="submit", tab_close_fails=True)
        self.assertTrue(page.get("browser_closed"))
        self.assertIn("the browser was closed, which signed it out", out)
        self.assertEqual(use["cleared"], "browser closed")

    def test_a_browser_that_cannot_be_closed_is_reported(self):
        out, page, use = self.interrupt(after="stuck", signal_on="submit", tab_close_fails=True, close_fails=True)
        self.assertIn("do not read the page; ask the user to run playwright-cli close", out)
        self.assertEqual(use["cleared"], "failed")

    def test_a_signal_before_the_password_leaves_the_page_alone(self):
        out, page, use = self.interrupt(signal_on="fill")   # while the username goes in
        self.assertNotIn("fill-secret", self.f.commands())
        self.assertFalse({"run-code", "tab-close", "close"} & set(self.f.commands()))
        self.assertEqual(use["result"], "terminated")
        self.assertNotIn("cleared", use)


class Settle(unittest.TestCase):
    """After submitting, a check of the page that fails never counts as the password gone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    assertNoSecret = Login.assertNoSecret

    def test_a_snapshot_that_keeps_failing_closes_the_tab(self):
        self.f.page(after="stay", snapshot_fails=True)
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertTrue(self.f.page_state().get("closed"))
        self.assertIn("the page could not be checked for the password", out)
        self.assertEqual(self.f.uses()[-1]["cleared"], "tab closed")

    def test_a_snapshot_that_fails_once_is_tried_again(self):
        self.f.page(after="stay", snapshot_fails=1)   # a navigation, say: the next check sees the password
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertNoSecret(out)
        self.assertEqual(self.f.page_state()["value"], "")
        self.assertIn("its password fields were cleared", out)
        self.assertEqual(self.f.uses()[-1]["cleared"], "fields")

    def test_an_address_that_cannot_be_read_closes_the_tab(self):
        self.f.page(after="url", href_fails=True)   # the password went into the address, which cannot be read
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertTrue(self.f.page_state().get("closed"))
        self.assertIn("could not be checked", out)

    def test_a_tab_that_will_not_close_closes_the_browser(self):
        self.f.page(after="stuck", tab_close_fails=True)
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertTrue(self.f.page_state().get("browser_closed"))
        self.assertIn("the password stayed on the page after its password fields were cleared", out)
        self.assertEqual(self.f.uses()[-1]["cleared"], "browser closed")


MOVED = {"url": "https://other.example/login", "mark": None, "refs_stale": True}   # another page took its place


class Binding(unittest.TestCase):
    """The password goes only into the field the helper checked: a page that changed while the login was fetched
    gets nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    assertNoSecret = Login.assertNoSecret

    def changed(self, then_page, *args):
        self.f.client(login="alice", password=SECRET, then_page=then_page)
        rc, out = self.f.run(*(args or ("--user", "e4", "--password", "e6")))
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertFalse({"fill", "fill-secret", "press", "click"} & set(self.f.commands()), out)
        self.assertEqual((self.f.page_state()["value"], self.f.page_state().get("user")), ("", None))
        self.assertIn("nothing was filled", out)
        self.assertNotIn("filled", self.f.uses()[-1])
        return out

    def test_the_password_goes_into_the_marked_field_only(self):
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 0, out)
        mark = self.f.page_state()["mark"]
        self.assertRegex(mark, r"^[0-9a-f]{16}$")
        fills = [c["args"] for c in self.f.cli_calls() if c["args"][0] == "fill-secret"]
        self.assertEqual(fills, [["fill-secret", '[data-playwright-login="%s"]' % mark]])
        self.f.page()
        self.assertEqual(self.f.run("--password", "e6")[0], 0)
        self.assertNotEqual(self.f.page_state()["mark"], mark)   # a new mark every run

    def test_a_page_that_moved_to_another_site_gets_nothing(self):
        out = self.changed(MOVED)
        self.assertIn("the password field went away while waiting for the login", out)

    def test_a_field_replaced_on_the_same_page_gets_nothing(self):
        self.changed({"mark": None})

    def test_a_form_pointed_elsewhere_gets_nothing(self):
        out = self.changed({"action": "http://other.example/collect?token=abc"})
        self.assertIn("the form changed to send the password to http://other.example/collect, which is not https", out)
        self.assertNotIn("token=abc", out)

    def test_the_same_field_after_its_page_changed_its_address(self):   # history.pushState: the same page
        self.f.client(login="alice", password=SECRET, then_page={"url": "https://example.com/login?step=2"})
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertIn("fill-secret", self.f.commands())

    def test_a_field_in_a_frame_is_filled_through_its_ref(self):
        self.f.page(depth=1)
        rc, out = self.f.run("--password", "f2e6")
        self.assertEqual(rc, 0, out)
        self.assertIn(["fill-secret", "f2e6"], [c["args"] for c in self.f.cli_calls()])

    def test_a_frame_that_changed_gets_nothing(self):
        self.f.page(depth=1)
        self.changed({"mark": None, "refs_stale": True}, "--password", "f2e6")

    def test_a_field_in_a_frame_needs_its_ref(self):
        self.f.page(depth=1)
        rc, out = self.f.run()   # the default target, input[type=password], is no ref
        self.assertEqual(rc, 1, out)
        self.assertIn("is in a frame within the page: pass the field's ref", out)
        self.assertEqual(self.f.kpxc_runs(), [])

    def test_the_username_page_is_bound_too(self):
        self.f.page(type="email", fields=0, after="password")
        self.f.client(login="alice", password=SECRET, then_page=MOVED)
        rc, out = self.f.run("--username-only", "--user", "e3")
        self.assertEqual(rc, 1, out)
        self.assertIn("the username field went away", out)
        self.assertNotIn("fill", self.f.commands())
        self.assertNotIn("user", self.f.page_state())


class Hold(unittest.TestCase):
    """A sign-in holds the session's browser from its first look at the page to its last, so no other command reads
    the page meanwhile; --scrub frees the browser after a sign-in that was killed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_command_of_a_sign_in_carries_the_token_and_the_hold_ends_with_it(self):
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 0, out)
        calls = self.f.cli_calls()
        self.assertEqual(calls[0]["args"][:2], ["--raw", "eval"])   # held from its first look at the page
        self.assertTrue(all(c["held"] and c["token"] == c["held"] for c in calls), calls)
        self.assertFalse(self.f.marker().exists())

    def test_a_held_browser_is_refused_before_anything_is_asked(self):
        self.f.hold(pid=dead_pid())
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertIn("a sign-in already holds this session's browser", out)
        self.assertIn("run playwright-login --scrub", out)
        self.assertEqual((self.f.cli_calls(), self.f.kpxc_runs()), ([], []))
        self.assertEqual(self.f.marker().read_text().splitlines()[0], "t0k3n")   # left alone

    def test_a_refusal_ends_the_hold(self):
        self.f.page(url="http://example.com/login")
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.f.marker().exists())

    def test_a_page_that_could_not_be_cleaned_stays_held(self):
        self.f.page(after="stuck", signal_on="submit", tab_close_fails=True, close_fails=True)
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1, out)
        self.assertTrue(self.f.marker().exists())
        self.assertEqual(stat.S_IMODE(self.f.marker().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.f.marker().parent.stat().st_mode), 0o700)

    def test_a_killed_sign_in_stays_held_until_scrubbed(self):
        self.f.client(login="alice", password=SECRET, hang=True)   # KeePassXC's dialog left open
        p = self.f.start("--password", "e6")
        self.f.wait_for_keepassxc()
        p.kill()
        p.communicate(timeout=30)
        token = self.f.marker().read_text().splitlines()[0]
        before, during = self.f.outdir / "unrelated.png", self.f.outdir / "page-9.yml"
        os.utime(before, (time.time() - 3600,) * 2)
        during.write_text("written while the sign-in held the browser")
        (self.f.state / "cli-calls.jsonl").unlink()
        rc, out = self.f.run("--scrub")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.f.page_state().get("closed"))
        self.assertIn("requests", self.f.commands())
        self.assertEqual((before.exists(), during.exists()), (True, False))
        self.assertFalse(self.f.marker().exists())
        self.assertTrue(all(c["token"] == token for c in self.f.cli_calls()))
        self.assertIn("closed the tab a cut-short sign-in left", out)
        self.assertIn("deleted 1 file", out)
        use = self.f.uses()[-1]
        self.assertEqual((use["mode"], use["result"], use["cleared"]), ("scrub", "ok", "tab closed"))

    def test_scrub_waits_for_a_sign_in_that_is_still_running(self):
        self.f.client(login="alice", password=SECRET, hang=True)
        p = self.f.start("--password", "e6")
        self.f.wait_for_keepassxc()
        rc, out = self.f.run("--scrub")
        self.assertEqual(rc, 1, out)
        self.assertIn("still signing in", out)
        self.assertTrue(self.f.marker().exists())
        self.assertNotIn("tab-close", self.f.commands())
        p.send_signal(signal.SIGTERM)   # unlike a kill, a signal lets the sign-in end its own hold
        p.communicate(timeout=30)
        self.assertFalse(self.f.marker().exists())

    def test_scrub_with_nothing_held(self):
        rc, out = self.f.run("--scrub")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing to do", out)
        self.assertEqual(self.f.cli_calls(), [])

    def test_scrub_that_cannot_close_keeps_the_browser_held(self):
        self.f.hold(pid=dead_pid())
        self.f.page(tab_close_fails=True, close_fails=True)
        rc, out = self.f.run("--scrub")
        self.assertEqual(rc, 1, out)
        self.assertIn("the browser stays blocked", out)
        self.assertTrue(self.f.marker().exists())

    def test_scrub_uses_the_browser_the_sign_in_used(self):
        self.f.hold(pid=dead_pid(), browser="alpha")
        rc, out = self.f.run("--scrub")
        self.assertEqual(rc, 0, out)
        self.assertEqual({c["session"] for c in self.f.cli_calls()}, {"alpha"})

    def test_scrub_takes_no_other_options(self):
        for args in (("--scrub", "-s", "alpha"), ("--scrub", "--user", "e4"), ("--scrub", "--passkey")):
            self.assertEqual(self.f.run(*args)[0], 2, args)


SIG = "c2lnbmF0dXJl-" + "Zm9v" * 6     # the answer's signature: never printed, never an argument
REQUEST = {"challenge": "AQID-vv8", "rpId": "example.com", "timeout": 55000, "userVerification": "preferred",
           "allowCredentials": [{"id": "CQgH", "type": "public-key", "transports": ["hybrid", "internal"]}]}
ANSWER = {"authenticatorAttachment": "platform", "id": "CQgH", "type": "public-key",
          "response": {"authenticatorData": "YXV0aGRhdGE", "clientDataJSON": "eyJ0eXBlIjoid2ViYXV0aG4uZ2V0In0",
                       "clientExtensionResults": {}, "signature": SIG, "userHandle": "dXNlci0x"}}


class Passkey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))
        self.f.client(credential=ANSWER)
        self.hold()

    def tearDown(self):
        self.tmp.cleanup()

    def hold(self, origin="https://example.com", page=(), **request):
        self.f.page(url=origin + "/verify", title="Verify",
                    held=json.dumps({"origin": origin, "request": dict(REQUEST, **request)}), **dict(page))

    def assertAnswerHidden(self, out):
        self.assertNotIn(SIG, out)
        self.assertTrue(all("relay" not in fr for fr in self.f.lines("proxy-received.jsonl")))
        for call in self.f.cli_calls():
            self.assertFalse(any(SIG in a for a in call["args"]), call)
            if call["stdin"]:
                self.assertEqual(call["args"], ["passkey-answer"])

    def test_the_answer_reaches_the_page_on_stdin(self):
        rc, out = self.f.run("--passkey")
        self.assertEqual(rc, 0, out)
        self.assertAnswerHidden(out)
        self.assertEqual(self.f.page_state()["answered"], ANSWER)
        answers = [c for c in self.f.cli_calls() if c["args"] == ["passkey-answer"]]
        self.assertEqual(len(answers), 1)
        self.assertIn("passkey request from https://example.com for 'example.com', allowing 1 passkey;", out)
        self.assertIn("the page is now https://example.com/console ('Console')", out)
        self.assertIn("requests", self.f.commands())
        run = self.f.kpxc_runs()[0]
        self.assertEqual(run[run.index(KPXC) + 1:run.index(KPXC) + 4], ["kpxc-client", "passkey", "https://example.com"])
        self.assertEqual(json.loads(run[run.index(KPXC) + 4]), REQUEST)
        self.assertIn("--network", run)
        self.assertIn(f"{self.f.connection}:/run/kpxc/connection.json:ro", run)

    def test_a_keepassxc_refusal_cancels_the_page_request(self):
        self.f.client(error="the passkey request was denied in KeePassXC, or its dialog timed out")
        rc, out = self.f.run("--passkey")
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("was denied in KeePassXC"), 1, out)
        self.assertIn("other sign-in options", out)
        self.assertTrue(self.f.page_state().get("canceled"))
        self.assertNotIn("passkey-answer", self.f.commands())

    def test_a_page_that_stopped_waiting(self):
        self.hold(page={"gave_up": True})
        rc, out = self.f.run("--passkey")
        self.assertEqual(rc, 1)
        self.assertAnswerHidden(out)
        self.assertIn("stopped waiting before KeePassXC answered", out)
        self.assertIn("requests", self.f.commands())

    def test_refusals_before_keepassxc_is_asked(self):
        for setup, why in ((lambda: self.f.page(held=None), "press the site's passkey button first"),
                           (lambda: self.f.page(held="none"), "playwright-cli-pull"),
                           (lambda: self.hold(origin="http://example.com"), "not https"),
                           (lambda: self.hold(timeout=3000), "under 5 seconds")):
            with self.subTest(why=why):
                setup()
                (self.f.state / "docker-calls.jsonl").unlink(missing_ok=True)
                rc, out = self.f.run("--passkey")
                self.assertEqual(rc, 1)
                self.assertIn(why, out)
                self.assertEqual(self.f.kpxc_runs(), [])

    def test_login_options_are_refused(self):
        rc, out = self.f.run("--passkey", "--user", "e4")
        self.assertEqual(rc, 2)
        self.assertIn("--passkey takes no --user", out)
        self.assertEqual(self.f.kpxc_runs(), [])


class UsernameOnly(unittest.TestCase):
    """--username-only, for a site that asks for the username on a page of its own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))
        self.f.page(type="email", fields=0, after="password")

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_the_username_goes_into_the_page(self):
        rc, out = self.f.run("--username-only", "--user", "e3")
        self.assertEqual(rc, 0, out)
        page = self.f.page_state()
        self.assertEqual(page["user"], "alice")
        self.assertTrue(page["submitted"])
        self.assertEqual(page["value"], "")
        self.assertNotIn("fill-secret", self.f.commands())
        for form in (SECRET, "pa ss", "w%C3%B6rd", "pa+ss", "&quot;"):
            self.assertNotIn(form, out)
        for call in self.f.cli_calls():
            self.assertFalse(any("ss/w" in a for a in call["args"]), call)
            self.assertEqual(call["stdin"], "")
        run = self.f.kpxc_runs()[0]
        self.assertEqual(run[run.index("kpxc-client") + 1:], ["login", "https://example.com/login"])
        self.assertIn("it asks for the password: run playwright-login without --user", out)

    def test_a_named_login(self):
        rc, out = self.f.run("--username-only", "--user", "e3", "--as", "alice")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.f.kpxc_runs()[0][-2:], ["--as", "alice"])
        self.assertIn("with the same --as", out)

    def test_no_password_page_yet(self):
        self.f.page(type="email", fields=0, after="navigate")
        rc, out = self.f.run("--username-only", "--user", "e3")
        self.assertEqual(rc, 0, out)
        self.assertIn("no password field yet", out)

    def test_refusals_before_keepassxc_is_asked(self):
        for page, why in ((dict(type="password", fields=1), "is a password field"),
                          (dict(url="http://example.com/login"), "not https"),
                          (dict(action="http://example.com/next"), "not https")):
            with self.subTest(why=why):
                self.f.page(**dict(dict(type="email", fields=0), **page))
                for log in ("docker-calls.jsonl", "cli-calls.jsonl"):
                    (self.f.state / log).unlink(missing_ok=True)
                rc, out = self.f.run("--username-only", "--user", "e3")
                self.assertEqual(rc, 1, out)
                self.assertIn(why, out)
                self.assertEqual(self.f.kpxc_runs(), [])
                self.assertNotIn("fill", self.f.commands())

    def test_options_it_cannot_take(self):
        for args in (("--username-only",), ("--username-only", "--user", "e3", "--password", "e4"),
                     ("--username-only", "--user", "e3", "--passkey")):
            with self.subTest(args=args):
                rc, out = self.f.run(*args)
                self.assertEqual(rc, 2, out)
        self.assertEqual(self.f.kpxc_runs(), [])


class UseLog(unittest.TestCase):
    """Every run appends one line to the use log, and no line holds a password or a passkey answer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def only_use(self):
        uses = self.f.uses()
        self.assertEqual(len(uses), 1, uses)
        return uses[0]

    def test_a_login_is_logged_without_the_password_or_the_query(self):
        self.f.page(url="https://example.com/login?next=%2Fhome&token=abc#frag")
        rc, out = self.f.run("--user", "e3", "--password", "e4")
        self.assertEqual(rc, 0, out)
        use = self.only_use()
        self.assertEqual({k: use.get(k) for k in ("mode", "result", "session", "page", "asked", "login", "filled",
                                                 "landed")},
                         dict(mode="login", result="ok", session=SID, page="https://example.com/login",
                              asked="login", login="alice", filled="username and password",
                              landed="https://example.com/home"))
        self.assertEqual(use["project"], str(self.f.project.resolve()))
        self.assertRegex(use["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertIsInstance(use["seconds"], float)
        text = self.f.log_file().read_text()
        for form in (SECRET, "pa ss", "w%C3%B6rd", "w\\u00f6rd", "pa+ss", "token=abc", "frag"):
            self.assertNotIn(form, text)

    def test_every_run_appends_one_line(self):
        self.assertEqual(self.f.run("--status")[0], 0)
        self.assertEqual(self.f.run("--user", "e3")[0], 0)
        self.f.page(url="http://example.com/login")
        self.assertEqual(self.f.run("--user", "e3")[0], 1)
        uses = self.f.uses()
        self.assertEqual([(u["mode"], u["result"], u.get("asked")) for u in uses],
                         [("status", "ok", "status"), ("login", "ok", "login"), ("login", "stopped", None)])
        self.assertIn("not https", uses[2]["reason"])   # refused before KeePassXC was asked

    def test_a_keepassxc_refusal_is_logged_with_its_reason(self):
        self.f.client(error="the request was denied in KeePassXC")
        rc, out = self.f.run("--user", "e3", "--as", "bob")
        self.assertEqual(rc, 1, out)
        use = self.only_use()
        self.assertEqual((use["result"], use["asked"], use["as"], use["reason"]),
                         ("stopped", "login", "bob", "the request was denied in KeePassXC"))
        self.assertNotIn("login", use)
        self.assertNotIn("filled", use)

    def test_the_username_step_is_logged(self):
        self.f.page(type="email", fields=0, after="password")
        rc, out = self.f.run("--username-only", "--user", "e3")
        self.assertEqual(rc, 0, out)
        use = self.only_use()
        self.assertEqual({k: use.get(k) for k in ("mode", "result", "asked", "login", "filled", "landed")},
                         dict(mode="username", result="ok", asked="login", login="alice", filled="username",
                              landed="https://example.com/login/password"))
        self.assertNotIn("pa ss", self.f.log_file().read_text())

    def test_a_passkey_is_logged_without_its_answer(self):
        self.f.client(credential=ANSWER)
        self.f.page(url="https://example.com/verify?state=xyz", title="Verify",
                    held=json.dumps({"origin": "https://example.com", "request": REQUEST}))
        rc, out = self.f.run("--passkey")
        self.assertEqual(rc, 0, out)
        use = self.only_use()
        self.assertEqual({k: use.get(k) for k in ("mode", "result", "page", "asked", "rp", "allowed", "filled",
                                                 "landed")},
                         dict(mode="passkey", result="ok", page="https://example.com/verify", asked="passkey",
                              rp="example.com", allowed=1, filled="passkey answer",
                              landed="https://example.com/console"))
        text = self.f.log_file().read_text()
        for v in (SIG, *(v for v in ANSWER["response"].values() if isinstance(v, str))):
            self.assertNotIn(v, text)

    def test_the_log_is_private(self):
        self.f.run("--status")
        self.assertEqual(stat.S_IMODE(self.f.log_file().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.f.log_file().parent.stat().st_mode), 0o700)

    def test_a_run_that_cannot_be_logged_does_not_start(self):
        self.f.state_home.write_text("")   # a file where the log's folder would go
        rc, out = self.f.run("--user", "e3")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot write the use log", out)
        self.assertEqual(self.f.kpxc_runs(), [])
        self.assertEqual(self.f.cli_calls(), [])

    def test_a_run_ended_by_a_signal_is_logged(self):
        self.f.client(login="alice", password=SECRET, hang=True)   # KeePassXC's dialog left open
        p = self.f.start("--user", "e3")
        deadline = time.monotonic() + 30
        while not self.f.kpxc_runs() and time.monotonic() < deadline:
            time.sleep(0.2)
        time.sleep(1)
        p.send_signal(signal.SIGTERM)
        out = p.communicate(timeout=30)[0].decode()
        self.assertEqual(p.returncode, 1, out)
        use = self.only_use()
        self.assertEqual((use["result"], use["reason"], use["asked"]), ("terminated", "ended by SIGTERM", "login"))
        self.assertNotIn("login", use)
        self.assertNotIn("cleared", use)   # nothing was filled, so the page was left alone
        self.assertFalse({"fill-secret", "run-code", "tab-close", "close"} & set(self.f.commands()))


class Source(unittest.TestCase):
    """--source: where passwords come from, chosen once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_with_no_choice_and_no_connection_the_user_is_asked(self):
        self.f.connection.unlink()
        for args in ((), ("--status",), ("--username-only", "--user", "e4")):
            rc, out = self.f.run(*args)
            self.assertEqual(rc, 1)
            self.assertIn("no password source is chosen", out)
            self.assertIn("--source dialog", out)
        self.assertEqual((self.f.kpxc_runs(), self.f.cli_calls(), self.f.dialogs()), ([], [], []))

    def test_a_helper_connected_before_the_choice_keeps_keepassxc(self):
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.f.kpxc_runs()), 1)
        self.assertEqual(self.f.dialogs(), [])

    @unittest.skipUnless(sys.platform == "darwin", "the password dialog is macOS only")
    def test_the_choice_is_saved_privately(self):
        rc, out = self.f.run("--source", "dialog")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.f.settings().read_text()), {"source": "dialog"})
        self.assertEqual(stat.S_IMODE(self.f.settings().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.f.settings().parent.stat().st_mode), 0o700)
        rc, out = self.f.run("--source", "keepassxc")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.f.settings().read_text()), {"source": "keepassxc"})
        self.assertIn("which this helper is connected to", out)
        self.assertEqual([u["mode"] for u in self.f.uses()], ["source", "source"])
        self.assertEqual((self.f.kpxc_runs(), self.f.cli_calls(), self.f.dialogs()), ([], [], []))

    def test_keepassxc_without_a_connection_says_to_connect(self):
        self.f.connection.unlink()
        rc, out = self.f.run("--source", "keepassxc")
        self.assertEqual(rc, 0, out)
        self.assertIn("run playwright-login --connect", out)
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1)
        self.assertIn("playwright-login --connect", out)
        self.assertEqual(self.f.kpxc_runs(), [])

    def test_a_broken_or_unknown_setting_stops(self):
        for text, why in (("not json", "is unreadable"), ('["dialog"]', "is unreadable"),
                          ('{"source": "1password"}', "unknown password source")):
            self.f.settings().write_text(text)
            rc, out = self.f.run("--password", "e6")
            self.assertEqual(rc, 1)
            self.assertIn(why, out)
        self.assertEqual((self.f.kpxc_runs(), self.f.dialogs()), ([], []))

    def test_source_takes_no_other_options(self):
        for args in (("--source", "dialog", "--as", "bob"), ("--source", "dialog", "--user", "e4"),
                     ("--source", "lastpass"), ("--source", "dialog", "--status")):
            rc, _ = self.f.run(*args)
            self.assertEqual(rc, 2, args)
        self.assertFalse(self.f.settings().exists())


@unittest.skipUnless(sys.platform == "darwin", "the password dialog is macOS only")
class Dialog(unittest.TestCase):
    """--source dialog: the user types the password into a dialog; KeePassXC is never asked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fake(pathlib.Path(self.tmp.name))
        self.f.connection.unlink()
        self.f.source("dialog")

    def tearDown(self):
        self.tmp.cleanup()

    assertNoSecret = Login.assertNoSecret

    def test_the_typed_password_reaches_the_page_on_stdin_only(self):
        rc, out = self.f.run("--user", "e4", "--password", "e6", "--as", "bob")
        self.assertEqual(rc, 0, out)
        self.assertNoSecret(out)
        calls = [(c["args"], c["stdin"]) for c in self.f.cli_calls()]
        self.assertIn((["--raw", "fill", "e4", "bob"], ""), calls)
        marked = '[data-playwright-login="%s"]' % self.f.page_state()["mark"]
        self.assertEqual([c for c in calls if c[0][0] == "fill-secret"], [(["fill-secret", marked], SECRET + "\n")])
        self.assertIn("requests", self.f.commands())
        self.assertIn("the page is now https://example.com/home ('Home')", out)
        self.assertEqual(self.f.kpxc_runs(), [])
        [argv] = self.f.dialogs()
        self.assertEqual(argv[0], "-e")
        script, prompt, limit = argv[1:]
        self.assertIn("with hidden answer", script)
        self.assertNotIn("example.com", script)   # the page's host is an argument, never AppleScript
        self.assertTrue(prompt.startswith("Password for bob at example.com\n"), prompt)
        self.assertEqual(limit, "30")

    def test_a_page_that_moved_while_the_user_typed_gets_nothing(self):
        self.f.dialog(stdout=SECRET + "\n", then_page=MOVED)
        rc, out = self.f.run("--password", "e6", "--as", "bob")
        self.assertEqual(rc, 1, out)
        self.assertNoSecret(out)
        self.assertIn("nothing was filled", out)
        self.assertNotIn("fill-secret", self.f.commands())

    def test_the_log_says_the_user_was_asked(self):
        self.f.run("--password", "e6", "--as", "bob")
        [use] = self.f.uses()
        self.assertEqual((use["asked"], use["login"], use["filled"], use["result"]),
                         ("dialog", "bob", "password", "ok"))
        self.assertNotIn("ss/w", self.f.log_file().read_text())

    def test_a_username_field_needs_as(self):
        rc, out = self.f.run("--user", "e4", "--password", "e6")
        self.assertEqual(rc, 1)
        self.assertIn("rerun with --as <username>", out)
        self.assertEqual((self.f.dialogs(), self.f.cli_calls()), ([], []))

    def test_a_page_that_is_not_https_is_refused_before_the_user_is_asked(self):
        self.f.page(url="http://example.com/login")
        rc, out = self.f.run("--password", "e6")
        self.assertEqual(rc, 1)
        self.assertIn("not https", out)
        self.assertEqual(self.f.dialogs(), [])

    def test_a_dialog_without_a_password_fills_nothing(self):
        for answer, why in ((dict(stderr="execution error: User canceled. (-128)\n", code=1),
                             "the user canceled the password dialog"),
                            (dict(stdout="\n"), "timed out"),
                            (dict(stderr="execution error: Not authorized to send Apple events to System Events. "
                                         "(-1743)\n", code=1), "sandbox.excludedCommands must list it")):
            self.f.dialog(**answer)
            rc, out = self.f.run("--password", "e6")
            self.assertEqual(rc, 1)
            self.assertIn(why, out)
            self.assertNotIn("fill-secret", self.f.commands())

    def test_the_username_page_fills_the_as_username_without_asking(self):
        self.f.page(type="email", fields=0, after="password")
        rc, out = self.f.run("--username-only", "--user", "e3", "--as", "bob")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.f.page_state()["user"], "bob")
        self.assertEqual((self.f.dialogs(), self.f.kpxc_runs()), ([], []))
        rc, out = self.f.run("--username-only", "--user", "e3")
        self.assertEqual(rc, 1)
        self.assertIn("rerun with --as", out)

    def test_status(self):
        rc, out = self.f.run("--status")
        self.assertEqual(rc, 0, out)
        self.assertIn("passwords: the user types each one into a dialog", out)
        self.assertIn("passkeys: none", out)
        self.assertEqual((self.f.dialogs(), self.f.kpxc_runs()), ([], []))

    def test_a_passkey_request_without_keepassxc_is_canceled(self):
        self.f.page(url="https://example.com/verify", title="Verify",
                    held=json.dumps({"origin": "https://example.com", "request": REQUEST}))
        rc, out = self.f.run("--passkey")
        self.assertEqual(rc, 1)
        self.assertIn("playwright-login --connect", out)
        self.assertIn("the page's passkey request was canceled", out)
        self.assertTrue(self.f.page_state().get("canceled"))
        self.assertEqual(self.f.kpxc_runs(), [])


class Connect(unittest.TestCase):
    def test_connect_stores_the_connection_privately(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fake(pathlib.Path(tmp))
            f.connection.unlink()
            f.connection.parent.rmdir()
            rc, out = f.run("--connect")
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(f.connection.read_text()), {"id": "fake-conn", "idKey": "S0VZ" * 11})
            self.assertEqual(stat.S_IMODE(f.connection.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(f.connection.parent.stat().st_mode), 0o700)
            self.assertNotIn("S0VZ", out)
            run = f.kpxc_runs()[0]
            self.assertFalse(any("connection.json" in a for a in run))   # nothing to mount yet


if __name__ == "__main__":
    unittest.main()
