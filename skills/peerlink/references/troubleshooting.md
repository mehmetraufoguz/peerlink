# peerlink troubleshooting

Start with `peerlink doctor`: every line is ok, warn or FAIL, and the "next step" list says what to do. Then use this
table for anything it doesn't resolve. Commands that ask for the pairing code (`peerlink setup`, `peerlink secret`) must
be run by the user, never typed into the chat.

| Symptom | Cause | Do |
|---|---|---|
| `ensure.sh --check` exits 3 | only the skill is installed, not the peerlink command | install it (setup step 2) |
| `doctor`: no config / no pairing code | this computer was never paired | the user runs `peerlink setup` |
| `doctor`: no other computer added yet | pairing is half done | `peerlink peer add <address of the other computer>` |
| `doctor`: relay DOWN | the background program isn't running | `peerlink up -d`; to survive reboots, `peerlink autostart on` |
| `doctor`: autostart is off | it won't start after a reboot | `peerlink autostart on` (macOS launchd, Linux systemd --user, Windows Startup folder; on Windows it isn't restarted after a crash) |
| `doctor`: the Claude Code skill is not installed / out of date | skill copy missing or old | `peerlink skill` |
| peer `401: pairing code mismatch` | the computers use different pairing codes | the user runs `peerlink secret` and enters the same code on both |
| peer `timed out` | wrong address, computer is off, or a firewall blocks port 7437 | check the address with `ping`; run `peerlink doctor` on the other computer; on Windows add the inbound TCP 7437 rule (`doctor` prints the command) |
| peer `connection refused` | the computer is on but peerlink isn't running there | `peerlink up -d` on it (you can't, tell the user) |
| peer `has the same label as you` | two computers chose the same name | `peerlink label <new name>` on one of them |
| messages go out but no reply comes back | the other computer can't reach this one | Windows firewall, or several network adapters: add `"advertise": "<this computer's IP>"` to the config, then `peerlink restart` |
| the other computer's address changed | DHCP gave it a new IP | usually nothing: peerlink learns the new address from the peer's own request and `peerlink who` shows UP. Still DOWN a minute later: `peerlink peer rm <old>` then `peerlink peer add <new>` (or use its `.local` name) |
| Wi-Fi changed, or the computer slept or was off for a long time | network and IP changed | nothing to do, it recovers on its own (about 15 s); `peerlink who` shows each peer's UP/DOWN state and how long |
| adding a third computer | peer lists are incomplete | install + `peerlink setup` on it; `peerlink peer add <its address>` on each existing computer |
| the name or pairing code must change | | `peerlink label <name>`; `peerlink secret` (the user runs it; use the same code everywhere) |
| settings changed but the old ones still apply | the background program wasn't restarted | `peer add/rm`, `label` and `secret` restart it themselves; after editing the config by hand run `peerlink restart` |
| `peerlink up`: "relay is already running" | started twice | not an error; stop it with `peerlink down` |
| relay UP but `ListAgents` shows no remote sessions | stale entries, or a new Claude Code changed the protocol | `peerlink clean`, call `ListAgents` again; check the version warning in `doctor` (re-verify with `scripts/probe_listener.py` in the repo) |
| `peerlink: command not found` | the terminal predates the install | open a new terminal, or run `python3 -m peerlink` (Windows: `python -m peerlink`) |
| `SendMessage` succeeded but no reply | the other session is in a different permission mode, so the message waits for approval or was refused | its notice (held, denied, expired, dropped) arrives as a notification; if not, run `peerlink update` on both computers. Silence is not approval: tell the user |
| `send`: no single match | the name is ambiguous or wrong | get the exact name with `peerlink who --host <address>`; unnamed sessions are `session-<pid>` |
| `doctor`: 0 local sessions | no Claude Code session is running on this computer | fine: you can write out, nobody can write to you |
| `claude --version` differs from the tested one | newer Claude Code | ignore it if things work |

## Handy facts

- Command: `peerlink`, or `python3 -m peerlink` from a checkout. Settings: `~/.config/peerlink/config.json`
  (`secret`, `peers`, `label`, `port`, `bind`, `advertise`, `interval`); prefer `peerlink setup`, `peer add|rm|ls`,
  `label`, `secret`, `config` over editing it. Log: `~/.peerlink.log`. Port: 7437.
- A remote session is represented by a local stand-in registered in `~/.claude/sessions/` (its file contains
  `peerlinkProxy`). Protocol details: `docs/PROTOCOL.md` in the repo.
- Lifecycle: `peerlink up -d`, `down`, `restart`, `autostart on|off|status`, `update`, `skill`.
