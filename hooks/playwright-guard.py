#!/usr/bin/env python3
"""The decision half of the playwright-guard PreToolUse hook. The `playwright-guard` wrapper runs it only when the
hook input mentions the web-browser agent, PW_HOST_PORTS or set-ports, and blocks the call if it fails.

Reads the hook input on stdin and prints a decision, or nothing to leave the call to Claude Code's usual rules:

- A Bash call from the web-browser agent (agent_type "web-browser", or "<plugin>:web-browser" when a plugin
  provides it) is allowed only as one plain
  `playwright-cli ...` command: nothing the shell would read as a second command or expand outside single
  quotes, no VAR=value prefix. The hook rebuilds it as `PW_AGENT=<id> playwright-cli -s=web-<id> ...`, with <id>
  the first 8 lowercase letters and digits of the agent's id: PW_AGENT makes the shim run it in the agent's own
  container, network and output directory, so the agent never reaches the main agent's browser, which may be signed
  in to a site, or its files, and parallel agents never share one. Anything else the agent calls is denied.
- In auto mode, any other Bash call that would open a host port to the browser (PW_HOST_PORTS or pw-egress
  set-ports, alongside playwright-cli or pw-egress) asks the user. Without this the auto-mode classifier decides,
  and approves it. Other modes already ask unless the user allowed the command.

Stdlib only, Python 3.9.
"""
import json
import re
import shlex
import sys

AGENT = "web-browser"
OPERATORS = set(";&|<>()\n")
ASK_MODES = {"auto"}


def shell_problem(cmd):
    """Why the shell would not run `cmd` as one plain command with literal arguments, or None."""
    quote = None  # None, "'" or '"'
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif quote == '"':
            if c == "\\":
                i += 1
            elif c == '"':
                quote = None
            elif c in "$`":
                return f"{c} inside double quotes is expanded by the shell; use single quotes"
        elif c == "\\":
            if cmd[i + 1:i + 2] == "\n":
                return "a line continuation"
            i += 1
        elif c in "'\"":
            quote = c
        elif c in "$`":
            return f"an unquoted {c} is expanded by the shell; single-quote it"
        elif c in OPERATORS:
            shown = "a newline" if c == "\n" else f"an unquoted {c}"
            return f"{shown} makes this more than one plain command; single-quote URLs and JavaScript"
        i += 1
    if quote:
        return "a quote is not closed"
    return None


def browser_command(cmd, name):
    """(the command with its browser set to `name`, None), or (None, why it is refused)."""
    problem = shell_problem(cmd)
    if problem:
        return None, problem
    argv = shlex.split(cmd)
    if not argv or argv[0] != "playwright-cli":
        return None, "the command must start with playwright-cli"
    rest, options_end = [], False
    for arg in argv[1:]:
        if not options_end:
            if arg == "--":
                options_end = True
            elif arg.startswith("-s="):
                continue
            elif arg.startswith("-s") or arg.startswith("--session"):
                return None, "leave out -s and --session: your browser is chosen for you"
        rest.append(arg)
    return shlex.join(["playwright-cli", f"-s={name}"] + rest), None


def opens_host_port(cmd):
    return ("PW_HOST_PORTS" in cmd or "set-ports" in cmd) and ("playwright-cli" in cmd or "pw-egress" in cmd)


def is_browser_agent(agent_type):
    """The web-browser agent under its own name or, provided by a plugin, as <plugin>:web-browser. Matching any
    plugin's name confines more, never less, so a renamed fork stays guarded."""
    return isinstance(agent_type, str) and (agent_type == AGENT or agent_type.endswith(":" + AGENT))


def decision(kind, reason, **extra):
    out = {"hookEventName": "PreToolUse", "permissionDecision": kind, "permissionDecisionReason": reason}
    out.update(extra)
    return {"hookSpecificOutput": out}


def decide(data):
    tool = data.get("tool_name")
    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command") or ""
    if is_browser_agent(data.get("agent_type")):
        if tool != "Bash":
            return decision("deny", f"The web-browser agent may only run playwright-cli, not {tool}.")
        ident = re.sub(r"[^a-z0-9]", "", (data.get("agent_id") or data.get("session_id") or "").lower())[:8]
        ident = ident or "agent"
        new, problem = browser_command(cmd, f"web-{ident}")
        if problem:
            return decision("deny", f"Denied: {problem}. This agent may only run single plain playwright-cli "
                                    "commands.")
        return decision("allow", "A plain playwright-cli command in the web-browser agent's own browser.",
                        updatedInput=dict(tool_input, command=f"PW_AGENT={ident} {new}"))
    if tool == "Bash" and data.get("permission_mode") in ASK_MODES and opens_host_port(cmd):
        return decision("ask", "This opens a port on this computer to the Playwright browser, which only the "
                               "user may approve.")
    return None


def main():
    out = decide(json.load(sys.stdin))
    if out:
        json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
