# browser-kit

A Claude Code plugin that gives Claude a headless browser without installing a browser on your computer, and lets it sign in to sites without your password ever entering the conversation.

- **`playwright-cli`** runs the [Playwright CLI](https://github.com/microsoft/playwright-cli) in a Docker container that belongs to one Claude Code session. The browser's only way out is an egress proxy that refuses your computer and your local network. Nothing of Playwright is installed on the host.
- **The `web-browser` agent** reads untrusted pages (documentation, search results, links from issues) in a browser of its own and returns a summary, so page text stays out of your main conversation. A hook confines it to plain `playwright-cli` commands.
- **`playwright-login`** and the **`site-sign-in`** skill sign the browser in to a site. The password comes from [KeePassXC](https://keepassxc.org/), or you type it into a macOS dialog that names the site. Either way, the helper fills it in from stdin, so it is on no command line, and cleans it out of everything Claude can read afterward. A second step such as Duo Push works as usual. With KeePassXC, passkeys work too.

## Requirements

- macOS. The password dialog is macOS only. The KeePassXC path is written for macOS too.
- [Docker Desktop](https://www.docker.com/products/docker-desktop/), or another Docker engine, running.
- `/usr/bin/python3`, which comes with the Xcode Command Line Tools (`xcode-select --install`).
- KeePassXC with browser integration turned on, only if you want passwords and passkeys from it.

## Install

1. In Claude Code, add this repository as a marketplace and install the plugin:

   ```
   /plugin marketplace add mk-imagine/claude-browser-kit
   /plugin install browser-kit@browser-kit
   ```

2. Pull the browser images (about 1.4 GB unpacked, the first time):

   ```
   ! playwright-cli-pull
   ```

3. If you use Claude Code's sandbox, let the two tools run outside it. They need Docker, and `playwright-login` needs to show its dialog, both of which the sandbox blocks. A plugin can't change this setting, so add it to `~/.claude/settings.json` yourself:

   ```json
   {
     "sandbox": {
       "excludedCommands": ["playwright-cli *", "playwright-login *"]
     }
   }
   ```

   The exclusion applies only when the whole Bash call is the one command, so the skills tell Claude to call both tools bare, with no pipe, `cd` or `&&`.

4. Start a new Claude Code session.

The first time Claude needs to sign in, `playwright-login` asks it to ask you where passwords come from. You can also choose ahead of time:

```
! playwright-login --source dialog
```

or, to use KeePassXC (select the database the helper may read first; KeePassXC asks you to approve the connection, once):

```
! playwright-login --source keepassxc
! playwright-login --connect
```

## Use

Ask for something behind a sign-in, for example "sign in to canvas.example.edu and list my courses." Claude opens the sign-in page and runs `playwright-login` with the refs of the username and password fields.

- **With the dialog,** a dialog titled "playwright-login" asks for the password for your username at the site's host. Check the host before you type. Claude passes your username with `--as`; it will ask you for it if it doesn't know it.
- **With KeePassXC,** unlock the database and allow the login when KeePassXC asks.
- **Duo Push:** approve the push on your phone. If the page shows a Verified Push code, Claude reads it from the page and tells you. Answer No to "Is this your device?"; the browser forgets its cookies when it closes.

When the task is done, Claude signs out or runs `playwright-cli close`, which drops the browser's cookies. The session's containers and network are removed when the Claude Code session ends.

To test a web app running on your computer, Claude opens its port to the browser for the session with `playwright-cli --pw-host-ports=5173 open http://host.docker.internal:5173`. Claude Code asks you before any command that opens a port.

`playwright-login --status` reports the password source and whether it is ready. Every run of the helper appends a line to `~/.local/state/playwright-login/uses.jsonl`: when, which site, what was asked for, and the result. The line never contains a password.

## How the password stays out of the conversation

- Claude never asks for it, types it, or reads it. You give it to KeePassXC or to the dialog, never to the chat.
- The dialog's prompt, which names the page's host, is passed to `osascript` as an argument, never as part of the script, so nothing a page controls runs as AppleScript.
- The helper refuses a page or a form target that isn't `https`.
- It fills the password through `playwright-cli fill-secret`, which reads it from stdin, so it is on no command line.
- It fills only the field it checked, on the site the password was fetched for. If the page changed while KeePassXC or you were asked (it moved to another site, replaced the field, or pointed its form elsewhere), the helper stops with nothing filled.
- Every line the helper prints is redacted. Afterward it waits for the page to drop the password, clears any password field that still holds it, clears the browser's network log (which keeps the login request's body), and deletes every file in the output folder that contains it. If the site put the password in the page's address, it closes the tab.
- If the helper stops partway, after a timeout, an interruption or an error, it still takes the password off the page before it exits: it clears the password fields, or closes the tab, or as a last resort the browser.
- While it signs in, the browser takes commands only from the helper, so nothing else reads the page while the password is in it. If the helper is killed outright, the browser stays blocked until `playwright-login --scrub` closes the tab it left. This guards against mistakes and races, not against a Claude that sets out to get around it.
- It refuses to run in the `web-browser` agent's browser, which reads untrusted pages and must never be signed in.

## What it can't do

- One-time codes by text message or authenticator app.
- Sites that refuse automated browsers.
- Creating a passkey: the browser refuses a site's request to enroll one, as if you had dismissed the dialog.
- Passkeys without KeePassXC. The browser reports a built-in authenticator, so sites such as Duo may ask for one; without a KeePassXC connection, the helper cancels the request so the site offers its other options.

## Images

`playwright-cli/image.lock` pins three images by digest. The shim and the helper run only those, and `playwright-cli-pull` pulls only those, so Docker checks that each one is exactly what was pinned. All three are built in public by [mk-imagine/dev-infra](https://github.com/mk-imagine/dev-infra):

| Image | Source | What it is |
|-------|--------|------------|
| `ghcr.io/mk-imagine/playwright-cli` | [`playwright-cli/`](https://github.com/mk-imagine/dev-infra/tree/main/playwright-cli), [workflow](https://github.com/mk-imagine/dev-infra/blob/main/.github/workflows/build-playwright-cli.yml) | The Playwright CLI and headless Chromium. It holds every page's passkey request for the helper, and refuses passkey creation. |
| `ghcr.io/mk-imagine/playwright-egress` | [`playwright-egress/`](https://github.com/mk-imagine/dev-infra/tree/main/playwright-egress), [workflow](https://github.com/mk-imagine/dev-infra/blob/main/.github/workflows/build-playwright-egress.yml) | The browser's only way to the network. It refuses your computer and every local network. |
| `ghcr.io/mk-imagine/playwright-kpxc` | [`playwright-kpxc/`](https://github.com/mk-imagine/dev-infra/tree/main/playwright-kpxc), [workflow](https://github.com/mk-imagine/dev-infra/blob/main/.github/workflows/build-playwright-kpxc.yml) | The KeePassXC client, run with no network. Unused with the dialog. |

## Updating

Third-party plugins don't update on their own unless you turn that on. To update by hand:

```
/plugin marketplace update browser-kit
/plugin update browser-kit@browser-kit
! playwright-cli-pull
```

Then start a new session. A running browser keeps the image it started with.

## If you already have these tools

Don't install this plugin next to your own copies of `playwright-cli`, `playwright-login` or their hooks. Plugin hooks run in addition to the hooks in your settings, and a plugin's `bin/` comes after your own `PATH`, so your copies would win.

## Maintaining

- `tools/playwright-cli-sync` pulls the latest images, pins their digests in `playwright-cli/image.lock`, and regenerates `skills/playwright-cli/` from the CLI's own skill, with upstream's license and a notice of the changes. Review the diff, bump `version` in `.claude-plugin/plugin.json`, and commit on a branch.
- Tests need only Python 3.9 and fake Docker, KeePassXC and dialog stand-ins: `python3 tests/test_playwright_cli.py`, `tests/test_playwright_guard.py`, `tests/test_playwright_login.py`.
- `claude plugin validate .` checks the manifests.

## License

MIT; see [LICENSE](LICENSE). The one exception is `skills/playwright-cli/`, which is rewritten from the skill in Microsoft's [@playwright/cli](https://github.com/microsoft/playwright-cli) and stays under the Apache License 2.0: see the `LICENSE` and `NOTICE` in that folder.
