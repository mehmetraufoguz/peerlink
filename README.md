# peerlink

<p align="center"><b>Let Claude Code sessions on different computers message each other over your LAN.</b></p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-blue.svg">
  <img alt="Platforms: macOS, Linux, Windows" src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey.svg">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-brightgreen.svg">
  <a href="https://github.com/mehmetraufoguz/peerlink/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/mehmetraufoguz/peerlink?style=social"></a>
</p>

<p align="center">
  <img src="assets/peerlink-demo.gif" width="800" alt="Animation: a Claude Code session on a Mac sees a remote session on a Windows PC in ListAgents, sends it a message with SendMessage over the LAN, and gets the reply back.">
</p>

**peerlink** connects [Claude Code](https://claude.com/claude-code) sessions that run on **different machines on the
same network**. Sessions on a remote machine show up in `ListAgents` as `<machine name>/<session name>`; you message
them with the normal `SendMessage` tool and the reply comes back the same way. peerlink itself only talks over your
local network, never through the internet or Anthropic's servers.

It works on macOS, Linux and Windows, and the machines can be mixed (Mac ↔ Windows, for example). It is a single Python
file with no dependencies.

> peerlink is an independent open-source project. It is not affiliated with or endorsed by Anthropic. "Claude" and
> "Claude Code" are trademarks of Anthropic.

## Why peerlink

Claude Code's built-in cross-session messaging only reaches sessions on the **same computer**. If your agents live on
different machines, they can't talk to each other. peerlink bridges that gap:

- A backend agent on your Mac asks a frontend agent on your Windows PC whether an endpoint is ready.
- A session on a laptop hands work to a session on a beefier desktop or home-lab server.
- Several agents, one per machine, coordinate on a shared project without you copy-pasting between terminals.

It is not an MCP server and needs no changes to Claude Code. Remote sessions are exposed through the same local
messaging mechanism Claude Code already uses, so `ListAgents` and `SendMessage` work unchanged.

## Features

- **Remote sessions look local.** They are listed in `ListAgents` and reachable with `SendMessage`; replies and
  delivery receipts (held, denied, expired, dropped) travel back too.
- **LAN only.** Plain HTTP between machines on one port (7437), authenticated with a shared secret.
- **Cross-platform.** macOS, Linux and Windows, in any combination.
- **Zero dependencies.** Python 3.9+ standard library only.
- **Self-healing.** Survives Wi-Fi changes, DHCP address changes, laptop sleep and crashed helpers without a restart.
- **Guided setup.** `peerlink setup` asks three plain questions, starts peerlink and prints the steps for your other computer.
- **Ships a Claude Code skill** so Claude itself can install, diagnose and use peerlink for you.

## Install

Install peerlink on every computer you want to connect, then pair them (the last step below).

### The easy way: let Claude do it

Add the peerlink skill to Claude Code, then ask Claude to set things up:

```bash
npx skills add mehmetraufoguz/peerlink -g
```

> "Set up peerlink so my Claude sessions can talk to my other computer."

Claude installs peerlink and walks you through pairing in plain language. The one thing you run yourself is
`peerlink setup`, because it asks for a private pairing code that shouldn't pass through the chat.

### Or install it yourself

**Homebrew** (macOS, Linux):

```bash
brew install mehmetraufoguz/tap/peerlink
```

**Scoop** (Windows):

```powershell
scoop bucket add peerlink https://github.com/mehmetraufoguz/scoop-peerlink
scoop install peerlink
```

**One-line installer** (any OS; needs Python 3.9+ and git):

```bash
curl -fsSL https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.sh | bash
```

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.ps1)))
```

The one-line installer also adds the Claude Code skill. After a Homebrew or Scoop install, run `peerlink skill` to add
it. None of these connect to another machine yet. When the install finishes, **open a new terminal** so the command is
found.

### Pair your computers

Run this on each computer:

```bash
peerlink setup
```

It asks three things, and Enter is a fine answer to most of them:

| Question | What to enter |
|---|---|
| **Name of this computer** | A short name such as `macA` or `office-pc`. Your sessions appear as `macA/<session>` on the other computers, so every computer needs a different name. Enter accepts the suggestion (the hostname). |
| **Pairing code** | One short code, the same on every computer. **On the first computer press Enter:** a new code is made and shown. **On the others** paste that code (typing is hidden). |
| **Address of the other computer** | Its IP address, like `192.168.1.20`, or its name, like `macb.local`. Enter skips it for now; add it later with `peerlink peer add <address>`. |

Then it saves the settings, starts peerlink, offers to start it at login, and prints the exact steps to repeat on your
other computer. Once both computers are paired, `peerlink doctor` says `READY`.

To find a computer's address: macOS `ipconfig getifaddr en0` · Linux `hostname -I` · Windows `ipconfig` (IPv4 Address).

### Example with two computers

The Mac has address `192.168.1.10`, the Windows PC has `192.168.1.20`.

| | `peerlink setup` on the Mac | `peerlink setup` on Windows |
|---|---|---|
| Name | Enter (or `macA`) | `winB` |
| Pairing code | Enter, then note the code it shows | paste the Mac's code |
| Address | Enter to skip | `192.168.1.10` |

Last step, so the Mac knows the PC too: run `peerlink peer add 192.168.1.20` on the Mac (Windows prints this line for
you at the end). With three computers, each one needs the other two's addresses.

### Windows: firewall

Allow incoming connections once so other computers can reach Windows (run in an **administrator** PowerShell). Without
this, messages leave Windows but replies never come back:

```powershell
New-NetFirewallRule -DisplayName peerlink -Direction Inbound -Protocol TCP -LocalPort 7437 -Action Allow -Profile Private
```

Your network should be of type Private (`Get-NetConnectionProfile` shows `NetworkCategory : Private`). If it is
Public, use `-Profile Any` instead of `-Profile Private`.

## Usage

Once connected, inside a Claude Code session:

1. Call `ListAgents`. Rows with a slash, like `winB/Frontend`, are remote sessions.
2. Call `SendMessage` and put that exact name in `to`. The reply comes back the same way.

Naming your sessions makes this easier: `claude --name "API"`, or `/rename API` inside a session. Unnamed sessions are
listed as `session-<pid>`. The session on the other machine doesn't have to do anything; the relay just has to be
running there.

### Commands

| Command | What it does |
|---|---|
| `peerlink setup` | Pair this computer (asks name, pairing code, address of the other computer) and start peerlink |
| `peerlink who` | Relay status, local sessions, remote sessions |
| `peerlink doctor` | Check the installation and say what to do about any problem |
| `peerlink peer add <IP>` / `peer rm <IP>` / `peer ls` | Manage connected machines (the relay restarts itself) |
| `peerlink up -d` / `down` / `restart` | Start / stop / restart the relay |
| `peerlink autostart on` / `off` / `status` | Start the relay at login |
| `peerlink update` | Update to the latest version (with Homebrew or Scoop it prints the `brew upgrade` / `scoop update` command) |
| `peerlink skill` | Install or refresh the Claude Code skill |
| `peerlink label [name]` / `secret` / `config` | Show or change the name / change the pairing code / show the config |
| `peerlink send winB/"Frontend" "text"` | One-off message without a running relay (no reply comes back) |
| `peerlink clean` | Remove dead proxy entries |

To add a new machine, install and run `peerlink setup` on it, then run `peerlink peer add <new machine's IP>` on each
existing machine.

### Start at login

`peerlink setup` offers this; you can also run `peerlink autostart on` later. It uses launchd on macOS,
`systemd --user` on Linux (run `loginctl enable-linger $USER` once if it should start without a login session) and the
Startup folder on Windows. On macOS and Linux a crashed relay is restarted; on Windows it waits for the next login.

### Self-healing

A machine that was asleep for hours or switched Wi-Fi doesn't need `peerlink restart`. The relay watches its own state
and repairs it:

| Situation | What the relay does |
|---|---|
| It started before the network was up, or Wi-Fi changed (this machine's IP changed) | Re-detects its IP every cycle and rebuilds the proxies with the new address. Waits while there is no network and carries on when it returns. A fixed `advertise` in the config is left alone |
| A peer is unreachable (off, on another network, `.local` name doesn't resolve) | Retries every cycle with a short interval (at most ~15 s). Also tries the previously resolved IP and the IP the peer last called from, so even if the peer's IP changed via DHCP, one request from it to this machine is enough. Moves the proxies when the working address changes |
| The machine woke from sleep | Detects the wake-up and polls peers immediately |
| A proxy process is alive but its registration or socket was deleted, or it isn't responding | Respawns the proxy |
| The monitoring loop raised an error or got stuck | The loop doesn't die on errors; if it hangs, a watchdog starts a new one |

To see the state, run `peerlink who` (address, network, how long each peer has been UP/DOWN) or `peerlink doctor`.
Events are written to `~/.peerlink.log`; an unreachable peer is logged once, then at most every 10 minutes. Remembered
peer IPs live in `~/.config/peerlink/state.json` (not meant to be edited; safe to delete). None of this changes your
config; only if you edit `peers` or `advertise` by hand do you need `peerlink restart`.

### Update

```bash
peerlink update
```

With Homebrew run `brew upgrade peerlink`, with Scoop `scoop update peerlink`, then `peerlink restart` and `peerlink skill`.

## Troubleshooting

Run `peerlink doctor` first: it names the problem and the fix. Common cases:

| Symptom | Cause and fix |
|---|---|
| `peerlink` command not found | Open a new terminal. If that doesn't help: `python3 -m peerlink ...` (Windows: `python -m peerlink ...`) |
| `peer ... 401` | The pairing code differs between computers. Enter the same one with `peerlink secret` |
| `peer ... timed out` | Wrong IP, machine is off, or a firewall blocks port 7437 (Windows: the rule above) |
| `peer ... connection refused` | The machine is up but no relay is running there (`peerlink up -d`) |
| `peer ... has the same label as you` | Two machines picked the same name; run `peerlink label <new name>` on one |
| Messages go out but no reply comes back | The other machine can't reach this one: Windows firewall, or the wrong network adapter. On Windows with several adapters, add `"advertise": "<this machine's IP>"` to the config and run `peerlink restart` |
| Remote sessions missing from `ListAgents` | Wait 5 seconds; if still missing, run `peerlink who` and `peerlink doctor`. If a peer shows DOWN the relay retries on its own, no `restart` needed |

The log file is `~/.peerlink.log`.

## How it works

```
Machine A                                     Machine B
session X ──SendMessage "B/Y"──▶ proxy(B/Y) ──HTTP──▶ relay B ──▶ session Y
session X ◀── relay A ◀──HTTP── proxy(A/X) ◀──SendMessage "A/X"── session Y
```

Each machine runs one relay. The relay fetches the session list of every connected machine and starts a local **proxy
session** for each remote session. A proxy registers in Claude Code's session registry (`~/.claude/sessions/`) like a
real session. A message written to the proxy goes over HTTP to the relay on the other machine, which delivers it to the
target session using Claude Code's own local protocol. Replies, and the recipient's receipts (message held for
approval, denied, expired, dropped), come back the same way.

Between machines the transport is plain HTTP (port 7437), which is why operating systems can be mixed. Only the
endpoint **inside** a machine depends on the OS:

| | Local endpoint | Autostart |
|---|---|---|
| macOS | Unix socket `/tmp/cc-socks/<pid>.sock` | launchd |
| Linux | Unix socket `/tmp/cc-socks/<pid>.sock` | systemd --user |
| Windows | named pipe `\\.\pipe\LOCAL\cc-msg-<hex>` | Startup folder |

This difference lives in a single "platform layer" in `peerlink/relay.py`. The protocol is not documented by Claude
Code; [docs/PROTOCOL.md](docs/PROTOCOL.md) describes the wire format as observed.

## Security

- Every request is authenticated with a shared secret, the pairing code (`X-Peerlink-Secret` header). It lives only in a
  config file readable by your user and is never written to logs.
- HTTP is plain text: use peerlink only on networks you trust, and put a TLS reverse proxy in front of it if you need to.
- Sending a message to a remote session can make Claude on that machine act on behalf of its user. Claude Code's
  `crossSessionInbound` setting (`accept` / `hold` / `refuse`) applies to these messages too.
- Proxies register with their own random tokens; the real tokens of remote sessions never leave their machine.
- Once a session receives a message, it is part of that session's conversation like any other prompt, and is handled by
  Claude Code as usual.

## FAQ

**Can Claude Code sessions on different computers talk to each other?**
Not out of the box: the built-in messaging only works on one machine. peerlink makes remote sessions appear as local
ones so `ListAgents` and `SendMessage` work across machines.

**Do my messages go through the internet or Anthropic?**
peerlink only talks over your local network (HTTP between your machines). Once a session receives a message it is part of
that session's conversation, which Claude Code handles as it does any prompt.

**Does it work outside my home or office network?**
peerlink is designed and tested for a LAN. In principle anything that gives your machines a route to each other on TCP
port 7437 (a VPN, for example) should work, but that is untested, and since HTTP is plain text you should only do it
over a trusted tunnel.

**Is this an MCP server or a Claude Code plugin?**
No. It's a standalone relay plus an optional Claude Code skill. Claude Code itself is unmodified.

**Which Claude Code versions does it work with?**
See [Limits](#limits). The protocol is undocumented, so a future Claude Code release could change it.

## Limits

- Observed with Claude Code 2.1.296 (macOS) and 2.1.325 (Windows). If the registry format or the protocol changes it
  may break; re-verify with `scripts/probe_listener.py` (Windows: `probe_listener_win.py`).
- Tried live between two Macs with real sessions. Windows was tried live on one machine with a real session; Mac ↔ Windows
  and Linux haven't been tried live yet.
- Machines are connected by IPs you enter by hand; there is no automatic discovery.
- Machine-local features such as `notify_when_idle` don't work on remote sessions.

## Development

```bash
git clone https://github.com/mehmetraufoguz/peerlink.git && cd peerlink
python3 -m peerlink setup        # run straight from the checkout (Windows: python -m peerlink)
python3 scripts/receipt_test.py  # tests: no real session needed
python3 scripts/cli_test.py      # setup wizard, pairing code, skill command
```

Tests and manual experiments: [docs/TESTING.md](docs/TESTING.md). The Claude Code skill lives in
[skills/peerlink](skills/peerlink/SKILL.md) and can also be installed on its own with
`npx skills add mehmetraufoguz/peerlink -g`. The README animation is built from a Lottie file by `assets/build_demo.py`;
only the GIF is committed. License: MIT.
