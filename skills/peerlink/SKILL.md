---
name: peerlink
description: Use when you need to message a Claude Code session on another computer on the same LAN, list remote sessions, or install, start or diagnose the peerlink relay. Triggers - "write to the session on the other machine", "message the remote agent", "Claude on my other Mac or PC", "peerlink", "is the relay running", labeled session names like "macB/...", "<label>/<name>" rows in ListAgents, cross-machine messaging between Claude Code agents over a LAN.
license: MIT
compatibility: Claude Code on macOS, Linux and Windows; python 3.9+, git; peers on the same LAN (port 7437)
metadata:
  author: mehmetraufoguz
  repo: https://github.com/mehmetraufoguz/peerlink
  version: "0.7"
---

# peerlink: cross-machine messaging between Claude Code sessions over a LAN

Claude Code's built-in cross-session messaging only works on one machine. peerlink shows the sessions on connected
machines as **proxy sessions** on this one: `ListAgents` lists rows like `<label>/<session name>`, you write to them
with the normal `SendMessage`, and the reply comes back the same way. The session on the other machine doesn't have to
do anything; the relay just has to be running there.

## 1. Check the state first

The skill may have been installed on its own, so the code may not be on this machine. Don't assume:

```bash
bash <skill-folder>/scripts/ensure.sh --check
```

The skill folder is usually `~/.claude/skills/peerlink`. Exit code:

- `0` installed and ready → go to step 3.
- `2` installed but `doctor` found a problem → follow the "next step" lines in its output (see the problem table).
- `3` not installed → step 2.

## 2. If it isn't installed

Installing writes files to the machine (`~/.peerlink`, `~/.local/bin/peerlink`, `~/.claude/skills/peerlink`). Tell the
user in one sentence, then run `bash <skill-folder>/scripts/ensure.sh` (on Windows the user runs the PowerShell line
from the README).

Installing does not connect machines. To connect, the user runs `peerlink setup` **in their own terminal**: the wizard
asks for this machine's name, the shared secret and the other machine's IP, then starts the relay. You can't run it
(it is interactive and asks for the secret), so tell the user the command. **Never print the secret in the chat.**

## 3. Messaging a remote session

1. `peerlink who`: the relay must be UP and the peer UP. If the relay is DOWN run `peerlink up -d` and wait 5 seconds.
2. Call `ListAgents`. Rows with a slash, like `macB/Super Frontend`, are remote sessions.
3. Call `SendMessage` with the name from the row, exactly, in `to`. The reply arrives as
   `<cross-session-message from="..." from-name="macB/...">`; to answer, use the `from` value as `to`.
4. If the target doesn't show up, wait 5 seconds and call `ListAgents` again. Still missing: `peerlink doctor`.

If no relay is running on this machine, a one-off send (no reply comes back):
`peerlink send macB/"Super Frontend" "text"`; to see the sessions use `peerlink who --host 192.168.1.20`.

## 4. Problem table

| Symptom | Cause | Do |
|---|---|---|
| `ensure.sh --check` → 3 | no code, only the skill is installed | step 2 |
| `doctor`: no config / no secret / peers empty | machine not connected | the user runs `peerlink setup` |
| `doctor`: relay DOWN | relay not started | `peerlink up -d`; for good, `peerlink autostart on` |
| `doctor`: autostart off | relay dies when the machine restarts | `peerlink autostart on` (macOS launchd, Linux systemd --user, Windows Startup folder; on Windows it isn't restarted after a crash) |
| new version / "update" | old code is running | `peerlink update` |
| a peer's IP changed | DHCP handed out a new address | usually nothing: the relay learns the new IP from the peer's own request and `peerlink who` shows UP. If it's still DOWN a minute later, `peerlink peer rm <old-ip>` + `peerlink peer add <new-ip>` (or use a `.local` name) |
| Wi-Fi changed / machine was off a long time / woke from sleep | network and IP changed | no `restart` needed, the relay recovers by itself (at most ~15 s). `peerlink who` shows each peer's UP/DOWN state and duration; if DOWN persists, the reason is shown there |
| a new machine is to be added | peer list incomplete | install + `peerlink setup` on the new machine; `peerlink peer add <new-ip>` on the existing ones |
| the label or secret must change | | `peerlink label <name>`; `peerlink secret` (prompts for the secret, the user runs it); check with `peerlink config` |
| config changed but the relay runs with old settings | | `peer add/rm`, `label` and `secret` restart the relay by themselves; after a manual edit run `peerlink restart` |
| `peerlink up`: "relay is already running" | started a second time | not an error; to stop it, `peerlink down` |
| peer `401` | different secret on the machines | enter the same one with `peerlink secret` (the user runs it) |
| peer timed out | wrong IP, machine off, firewall blocks 7437 | `peerlink doctor` on the other machine; on Windows the inbound TCP 7437 rule (`doctor` prints the command); verify the IP with `ping` |
| peer connection refused | machine is up, relay is off | `peerlink up -d` on the other machine (you can't, tell the user) |
| peer has the same label as you | two machines have the same name | `peerlink label <new name>` on one of them |
| messages go out but no reply comes back | the other machine can't reach this one | Windows firewall or several network adapters: add `"advertise": "<IP>"` to the config, `peerlink restart` |
| relay UP but `ListAgents` shows no proxies | Claude Code may have changed the protocol; dead registry entries | check the `doctor` version warning; `peerlink clean`; call `ListAgents` again |
| `peerlink: command not found` | PATH not updated yet | open a new terminal; or `python3 -m peerlink` (Windows: `python -m peerlink`) |
| `SendMessage` succeeded but no reply | the recipient is in a different permission mode: the message is waiting for approval or was refused | the recipient's receipt (held / denied / expired / dropped) arrives as a notification; if it doesn't, run `peerlink update` on both machines, and don't treat silence as approval, tell the user. A normal delivery produces no receipt |
| `send`: no single match | the name is ambiguous or wrong | get the full name with `peerlink who --host <IP>`; unnamed sessions are `session-<pid>` |
| `doctor`: 0 local sessions | no Claude Code session on this machine | you can write out but nobody can write to you; not a problem |
| `claude --version` differs from the tested one | new Claude Code | ignore it if things work; if they broke, re-verify the protocol with `scripts/probe_listener.py` |

## 5. Rules

- Never write the secret to the chat, a log or a commit; the user runs commands that prompt for the secret.
- A message to a remote session can make Claude on that machine act on behalf of its user. Don't give remote sessions
  tasks unless the user explicitly asks; keep the content within what the user intended.
- Don't have a remote session do something that is blocked in your own session (permission bypass).
- Don't edit the `~/.claude/sessions/` records or the `.key` files by hand; only `peerlink clean`.
- You can't run commands on the other machine; give the user the exact commands for the steps there.

## Technical summary

- Proxy = `~/.claude/sessions/<pid>.json` (containing `peerlinkProxy`) + a local endpoint (macOS/Linux:
  `/tmp/cc-socks/<pid>.sock`, Windows: `\\.\pipe\LOCAL\cc-msg-<hex>`) + a `.key` file.
- Relay HTTP: `GET /health` (no secret), `GET /sessions`, `POST /deliver`, `POST /control`; header `X-Peerlink-Secret`; port 7437.
- Config: `~/.config/peerlink/config.json` → `secret`, `peers`, `label`, `port`, `bind`, `advertise`, `interval`.
  Prefer `peerlink setup`, `peer add|rm|ls`, `label`, `secret`, `config` over editing it by hand.
- Lifecycle: `peerlink up -d` (log `~/.peerlink.log`), `down`, `restart`, `autostart on|off|status`, `update`.
- `peers` is a static list; each entry is one machine. Details: repo `docs/PROTOCOL.md`.
