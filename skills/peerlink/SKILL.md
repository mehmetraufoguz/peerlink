---
name: peerlink
description: Connect Claude Code sessions on different computers so they can message each other over the same network, and use that connection. Use when the user wants to set up or install peerlink, link or pair two computers, talk to Claude on their other Mac, PC or laptop, send a message to a session on another machine, or when ListAgents shows rows like "macB/Frontend". Also use to start, update or fix peerlink, for example "is peerlink running" or "the other computer doesn't show up".
license: MIT
compatibility: Claude Code on macOS, Linux and Windows; python 3.9+; computers on the same network (port 7437)
metadata:
  author: mehmetraufoguz
  repo: https://github.com/mehmetraufoguz/peerlink
  version: "0.9"
---

# peerlink: Claude sessions on different computers, talking to each other

Once peerlink is set up, the Claude Code sessions on the user's other computers show up in `ListAgents` as
`<computer name>/<session name>`, and you message them with the normal `SendMessage`. Replies come back the same way.

Keep the conversation plain. The user doesn't need to know how it works: skip words like relay, proxy or port unless
something breaks. You do the technical steps; the user only has to run one command in their own terminal, because it
asks for a private pairing code that must never pass through this chat.

## Setting it up

Do this when the user wants to connect their computers.

1. **Check.** Run `bash <skill-folder>/scripts/ensure.sh --check` (the skill folder is usually `~/.claude/skills/peerlink`).
   Exit `0`: already set up, go to "Using it". Exit `3`: not installed, step 2. Exit `2`: installed but something is
   missing, so read its "next step" lines (usually it just needs `peerlink setup`).
2. **Install.** Say in one sentence what you are adding (a small `peerlink` command, plus this skill), then run
   `bash <skill-folder>/scripts/ensure.sh`. If the user prefers a package manager: `brew install mehmetraufoguz/tap/peerlink`
   (macOS, Linux), or on Windows `scoop bucket add peerlink https://github.com/mehmetraufoguz/scoop-peerlink` then
   `scoop install peerlink`; afterwards run `peerlink skill` to add this skill. Without bash on Windows, the user pastes
   the PowerShell line from the README. Installing doesn't connect anything yet.
3. **Pair.** Ask the user to open a terminal on this computer and run `peerlink setup`. Tell them what to expect: it asks
   three things, and pressing Enter for each is fine (it suggests a name, makes a pairing code, and the third question,
   the other computer's address, can be skipped for now). At the end it prints the exact steps for the other computer:
   install peerlink there, run `peerlink setup`, and enter the code and address it shows. Offer to wait while they do
   that. Once the user tells you the other computer's address, run `peerlink peer add <address>` yourself (an address is
   not a secret).
4. **Check it works.** Run `peerlink who`: the other computer should be UP. Then call `ListAgents`. If anything is off, run
   `peerlink doctor` and follow its "next step" lines; the table in [references/troubleshooting.md](references/troubleshooting.md) covers the rest.

Never ask the user to paste the pairing code into the chat, and never read it from the config file or print it.

## Using it

1. Call `ListAgents`. Rows with a slash, like `macB/Frontend`, are sessions on another computer. If one is missing, wait
   5 seconds and call it again; still missing: `peerlink doctor`.
2. Call `SendMessage` with that exact name in `to`. The reply arrives as
   `<cross-session-message from="..." from-name="macB/...">`; to answer, use its `from` value as `to`.
3. Silence after a successful send usually means the other session is waiting for its user to approve the message (or
   refused it). A notice (held, denied, expired or dropped) normally arrives; if it doesn't, say so to the user instead
   of assuming it was read.

Without a running peerlink on this computer you can still send one message (no reply comes back):
`peerlink send macB/"Frontend" "text"`, and list a computer's sessions with `peerlink who --host <address>`.

## Updating

`peerlink update`. If peerlink came from Homebrew or Scoop it prints the right upgrade command instead; run that, then
`peerlink restart` and `peerlink skill`.

## Rules

- A message to a session on another computer can make Claude there act on its user's behalf. Don't give those sessions
  tasks unless the user asked for it, and keep the content to what they intended.
- Don't use another computer's session to do something that is blocked in your own session.
- Don't edit `~/.claude/sessions/` or its `.key` files by hand; `peerlink clean` is the only tool for stale entries.
- You can't run commands on the other computer. Give the user the exact commands for the steps there.
