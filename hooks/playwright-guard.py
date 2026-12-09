#!/usr/bin/env python3
"""The decision half of the playwright-guard PreToolUse hook. The `playwright-guard` wrapper runs it only when the
hook input mentions the web-browser agent, --pw-host-ports or set-ports, and blocks the call if it fails.

Reads the hook input on stdin and prints a decision, or nothing to leave the call to Claude Code's usual rules:

- A Bash call from the web-browser agent (agent_type "web-browser", or "<plugin>:web-browser" when a plugin
  provides it) is allowed only as one plain `playwright-cli ...` command: nothing the shell would read as a second
  command or expand outside single quotes, no VAR=value prefix, none of the shim's own --pw- options. The hook
  rebuilds it as `playwright-cli --pw-agent=<id> -s=web-<id> ...`, with <id> the first 8 lowercase letters and
  digits of the agent's id: --pw-agent makes the shim run it in the agent's own container, network and output
  directory, so the agent never reaches the main agent's browser, which may be signed in to a site, or its files,
  and parallel agents never share one. The rebuilt command still starts with playwright-cli, so the user's sandbox
  exclusion for it applies; with a VAR=value prefix it would run sandboxed, without Docker. Anything else the
  agent calls is denied.
- Any other Bash call that would open a host port to the browser (--pw-host-ports, or pw-egress set-ports,
  alongside playwright-cli or pw-egress) asks the user, in every permission mode: an allow rule for playwright-cli
  covers the option, and in auto mode the classifier would approve it.

Stdlib only, Python 3.9.
"""
import json
import re
import shlex
import sys

AGENT = "web-browser"
OPERATORS = set(";&|<>()\n")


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


def browser_command(cmd, ident):
    """(the command run in agent `ident`'s own browser, None), or (None, why it is refused)."""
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
            elif arg.startswith("--pw-"):
                return None, "leave out --pw- options: your browser is chosen for you, and host ports are the user's"
        rest.append(arg)
    return shlex.join(["playwright-cli", f"--pw-agent={ident}", f"-s=web-{ident}"] + rest), None


def opens_host_port(cmd):
    return ("--pw-host-ports" in cmd or "set-ports" in cmd) and ("playwright-cli" in cmd or "pw-egress" in cmd)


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
        new, problem = browser_command(cmd, ident)
        if problem:
            return decision("deny", f"Denied: {problem}. This agent may only run single plain playwright-cli "
                                    "commands.")
        return decision("allow", "A plain playwright-cli command in the web-browser agent's own browser.",
                        updatedInput=dict(tool_input, command=new))
    if tool == "Bash" and opens_host_port(cmd):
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
