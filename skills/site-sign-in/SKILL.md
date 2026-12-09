---
name: site-sign-in
description: >-
  Sign this session's playwright-cli browser in to a website with the user's own login, without Claude asking for, seeing or typing a password: the helper takes the password from KeePassXC, or the user types it into a dialog that names the site. Use when a task needs pages behind a sign-in on a real https site (an account, console, dashboard, course or settings page, or a page that sends you to a login form), including a second step such as a push approval or a passkey. Not for public pages, which the web-browser agent reads, or for local dev servers, which use the project's test accounts.
allowed-tools: Bash(playwright-cli:*)
---

# Signing in to a site

`playwright-login` signs this session's `playwright-cli` browser in. You never ask the user for a password in the conversation, type one, or read one: the helper gets the password itself and fills it in from stdin. It prints only status lines. The password comes from one of two sources, which the user chooses once:

- **KeePassXC.** The helper fetches the login KeePassXC holds for the site. KeePassXC asks the user to unlock the database and to allow each login and each passkey, and locks the database again after each one.
- **A dialog.** The user types the password into a macOS dialog that names the site's host. The dialog asks only for the password, so you give the username with `--as`.

## Before you start

- **Sign in only from the main conversation.** If you are a subagent, stop and report that the task needs a sign-in. The `web-browser` agent can't sign in: it browses in a container of its own, and the helper refuses to run there.
- **Use only the helper.** Don't look for a password anywhere else, such as files, other password managers or the conversation. With KeePassXC, the sites you may sign in to are the ones the user keeps in the database the helper is connected to.
- **Call the helper bare:** `playwright-login ...` alone in the Bash call, with no pipe, `cd`, `&&`, or `VAR=` prefix. The user's settings let exactly that run outside Claude Code's sandbox, which the helper needs to reach Docker, KeePassXC and the dialog.
- **Local dev servers are out of scope** (`http://host.docker.internal:<port>`): the helper refuses any page that isn't `https`. Use a test account the project provides.
- **Run `playwright-login --status` first.** It reports the password source and whether it is ready, without any dialog.
  - `no password source is chosen`: ask the user whether to use KeePassXC or to type passwords into a dialog, then run `playwright-login --source keepassxc` or `playwright-login --source dialog`.
  - KeePassXC with no connection: ask the user before running `playwright-login --connect`. That command opens KeePassXC's dialog so the user can approve and name the connection, once.
- **The helper logs every run for the user** in `~/.local/state/playwright-login/uses.jsonl`, with no passwords or passkey answers. Never edit or delete that file.
- **Give every `playwright-login` call a Bash timeout of 360000 ms.** The helper waits up to 5 minutes for the user to answer KeePassXC or the dialog, and the default timeout would kill it partway through.
- **Run nothing else in the browser while the helper runs.** It holds the browser until the password is off the page, and `playwright-cli` refuses other commands meanwhile.

## Password sign-in

1. Open the sign-in page (`playwright-cli open <url>`, or click the site's Sign in link), then run `playwright-cli snapshot`.
2. Run `playwright-login --user <ref> --password <ref>`, using the refs of the username and password fields from the snapshot.
   - **With the dialog,** add `--as <username>` whenever you pass `--user`. If you don't know the username, ask the user for it. It isn't secret, unlike the password.
   - **A page that asks for the password alone:** leave out `--user`.
   - **A page that asks for the username alone:** run `playwright-login --username-only --user <ref>`, adding `--as` or `--submit` as needed. With KeePassXC it fills in the username KeePassXC holds for the site, and KeePassXC asks the user to allow it. With the dialog it fills in the `--as` username and asks nothing. On the password page, run the helper again without `--user`.
   - **A specific button:** add `--submit <ref>` to click it instead of submitting the form.
   - **Several logins in KeePassXC:** if the helper reports more than one for the site, ask the user which account, then rerun with `--as <username>`.
3. Tell the user what to watch for. With KeePassXC, it may ask them to unlock the database, then to allow the login. With the dialog, a dialog names the site: they should check the name before typing.
4. Read the status lines. The helper reports the page it ended on. Finishing its steps doesn't mean the site accepted the login. If it says a password field is still on the page, or the page it ended on looks like an error page, take a snapshot to see why: a wrong password, a captcha, another step, or a refusal.

## A second step

- **A push approval (such as Duo Push):** tell the user to approve it on their phone. If the page shows a code to enter in the app (Duo's Verified Push), read the code from the page and give it to the user. Take a snapshot to see when the page moves on.
- **"Is this your device?" or "Remember me" (Duo):** choose No. The browser forgets its cookies when it closes, so there is nothing to remember.
- **Wait for the redirects** after the second step before you open another page. Several sign-in services redirect through more than one page, and opening a page early can cut the sign-in off. If that happens, open the site's own sign-in address again: the session usually picks up where it stopped.
- **A one-time code by text message or authenticator app:** stop and tell the user. The helper can't fill one in.

## Passkey sign-in

Passkeys need KeePassXC, whichever source passwords come from. This covers a passkey asked for after the password, and a site that signs in with a passkey alone.

1. Click the site's passkey button (such as Verify, Use a passkey, or Sign in with a passkey). Some pages ask as soon as they load, with no button to click, such as Duo's "Use device verification": skip the click.
2. Right away, run `playwright-login --passkey`, with no other options. It waits up to 10 seconds for the page's request. The page itself stops waiting after its own timeout, often a minute or two.
3. Tell the user to unlock KeePassXC and approve the passkey. With KeePassXC as the password source too, the database was locked after the password step, so the user unlocks it twice.

Without a KeePassXC connection, the helper cancels the page's passkey request, so the site can offer its other options, such as a push. Ask the user before you use them.

## When the helper stops

It prints the reason. Each message below is shortened to its first words.

| The helper says | Do this |
|-----------------|---------|
| `no password source is chosen` | Ask the user whether to use KeePassXC or a dialog, then run `playwright-login --source keepassxc` or `--source dialog`. |
| `is unreadable`, or `unknown password source` | Ask the user to choose again with `--source`. |
| `rerun with --as`, or `the username comes from --as` | Ask the user for their username, then rerun with `--as <username>`. |
| `the user canceled the password dialog`, or `the password dialog timed out` | Ask the user before trying again. |
| `could not show the password dialog`, or `needs macOS` | The helper ran inside the sandbox, or not on a Mac. Check that you called it bare. If it still fails, tell the user what it said. |
| `not ready`, or `locked or closed` | Ask the user to unlock and select the database the helper is connected to, then run the same command again. |
| `did not accept the connection` | Another database is selected in KeePassXC. Ask the user to select the helper's database. |
| `not connected to KeePassXC yet`, `no stored connection`, or `unreadable` | Ask the user, then run `playwright-login --connect` with them present. |
| `no login for this site`, or `no passkey for this site` | The site isn't in the database, or the user denied the dialog. Ask the user. Don't try another way in. |
| `has N logins for this site` | Ask the user which account, then rerun with `--as <username>`. |
| `not a password field` | Take a snapshot and pass the password field's ref with `--password`. |
| `went away while waiting for the login`, or `the page moved from` | The page changed while KeePassXC or the user was asked, so nothing was filled. Take a snapshot, make sure the page is the sign-in page you meant, then run the helper again. If it keeps happening, tell the user. |
| `is in a frame within the page` | The field is inside a frame. Pass its ref from the snapshot with `--password` (or `--user`). |
| `refusing ... not https` | Stop and tell the user. Never sign in over `http`. |
| `did not answer within`, `denied in KeePassXC`, or `dialog timed out` | KeePassXC's dialog went unanswered or was denied. Ask the user before trying again. |
| `the tab was closed` | The password stayed on the page or in its address, or the helper stopped before the page dropped it, so the helper closed the tab. Open a new tab with `playwright-cli tab-new` and tell the user. |
| `the browser was closed` | The tab would not close, so the helper closed the browser, which signed it out. Open it again with `playwright-cli open` and tell the user. |
| `the browser could not be closed` | The password may still be on the page. Don't take a snapshot or read the page. Ask the user to run `playwright-cli close`. |
| `no passkey request is waiting`, `stops waiting in under 5 seconds`, or `stopped waiting before KeePassXC answered` | Click the passkey button again, then run `--passkey` right away. |
| `a domain other than its own`, or `refused the page's origin` (or `domain`) | Stop and tell the user. The page asked for another site's passkey. |
| `predates passkey support` | Ask the user to run `playwright-cli-pull` if they haven't, then to start a new Claude Code session. |
| `relay is not at`, or `closed the connection` | KeePassXC isn't running, or its browser integration is off. Ask the user. |
| `cannot write the use log` | Ask the user to fix the file or its folder. The helper won't run without its log. |
| `a sign-in already holds this session's browser`, or `playwright-cli` says `a sign-in holds this session's browser` | If a `playwright-login` you started is still running, wait for it. If not, a sign-in was cut short: run `playwright-login --scrub`, tell the user, then sign in again. |
| `still signing in` (from `--scrub`) | A `playwright-login` is still running. Wait for it to finish. |
| `the browser stays blocked` (from `--scrub`) | Tell the user. Ending the Claude Code session removes the browser. |
| `playwright-cli-pull` (the images are missing or not pinned) | Ask the user to run `playwright-cli-pull`. |
| The site's own page says it could not sign you in, asks you to try another device, or reports unusual activity | The site refuses automated browsers. Tell the user. Don't retry, and don't try to disguise the browser to get past it. |
| Anything else | Tell the user what it said, and don't retry on your own. |

When the helper refuses a passkey, it cancels the page's request, so the site can offer its other sign-in options. Ask the user before you use them.

## While signed in

- **Never read a password field's value or the login request's body,** whether through `eval`, `request`, `request-body` or anything else.
- **Signed-in pages hold the user's private data.** Read them here, and quote only what the task needs. Never pass a signed-in page, its snapshots or files from the output folder to a subagent.
- **Don't `state-save` a signed-in browser unless the user asks.** The file holds live session cookies and stays in the project folder.
- **What the helper can't do:**
  - A one-time code by text message or authenticator app.
  - A site that refuses automated browsers, such as Yahoo: it shows an error after the password ("try again from a different device").
  - Creating a passkey. The browser refuses a site's request to enroll one at once, as if the user had dismissed the dialog; skip any "add a passkey" offer.
- **When the task is done,** sign out through the site, or run `playwright-cli close`, which drops the browser's cookies.
