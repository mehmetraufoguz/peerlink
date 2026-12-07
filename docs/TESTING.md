# Testing

No real Claude session is needed. Run the commands from the repo root.

## Automated test

```bash
python3 scripts/receipt_test.py        # Windows: python scripts\receipt_test.py
```

Exit code 0 means everything passed (about 8 seconds). It is the same script on macOS, Linux and Windows; run it on each
platform separately, a green result on one says nothing about another.

The relay, the proxies and two fake sessions run in a temporary directory (`PEERLINK_SESS_DIR`, `PEERLINK_SOCK_DIR`).
Your real `~/.claude/sessions`, `~/.config/peerlink` and any running relay are not touched. The transport (Unix socket or
Windows named pipe) comes from the relay's own platform layer, so the test exercises the same code as production.

The fake recipient imitates the receipt behaviour of a real Claude: it records the pid of the connection that delivered
the message and, when writing the receipt, requires the process listening on the `from` address to have the same pid
(otherwise it records `wrong-endpoint`).

What it verifies:

- A message reaches the recipient and `from` is rewritten to the sender's proxy.
- The proxy process that listens on the `from` address is the one that connects to the recipient (the pid constraint).
- `held` → `delivered`, `denied` and `dropped` receipts (with `drop_reason` and `dropped_msg_ids` preserved) reach the sender.
- The reply path works (PING → PONG).
- `control` frames that aren't receipts, such as `rename`, are not forwarded.
- `POST /shutdown` stops the relay and deletes the proxy registry files.

To see that the test measures something, route delivery back through the relay (`if px:` → `if False:` in `hand_over`):
the pid-constraint and receipt steps should fail.

## Self-healing test

```bash
python3 scripts/selfheal_test.py       # Windows: python scripts\selfheal_test.py
```

About a minute. Same isolation (temporary directories, fake sessions); in addition, `detect_local_ip` in the relay
subprocess reads from a file (to imitate a network change) and the watchdog/proxy wait times are shortened. It verifies:

- When the IP changes, `advertise` is updated and the proxies are rebuilt; no needless churn when the network drops or
  the same IP comes back.
- A proxy whose registration or socket was deleted is respawned (the socket step is skipped on Windows: a pipe has no file).
- A stuck monitoring loop is replaced by the watchdog.
- When the peer address in the config is invalid, the peer's IP is learned from its own request; after a relay restart
  the remembered IP is used.
- A peer that returns a malformed response doesn't kill the loop.
- Waking from sleep (a wall-clock jump) is detected and the back-off is reset.

To see that the test measures something, break a repair: put a `return` at the top of `verify_proxies`, a `return` at the
top of `learn`, or turn the `self.on_wake(gap)` call in `reconcile` into `if False:`; the corresponding step should fail.

## Onboarding test

```bash
python3 scripts/cli_test.py            # Windows: python scripts\cli_test.py
```

About 20 seconds. Everything runs under a temporary HOME, so your real config, `~/.claude` and any running relay are
untouched. It also sets `PEERLINK_NO_SERVICE=1`, which hides launchd/systemd from peerlink: the service label is global,
not per-HOME, so without it a `down` or `restart` in the test would stop your real autostart service. Do the same in
any other script that runs `peerlink down`/`restart`/`setup` under a temporary HOME. It verifies:

- Pairing codes: format, uniqueness, and that typed or pasted codes are normalized (case, spaces, dashes) while older
  long secrets and self-chosen passphrases are left alone.
- The interactive `peerlink setup` prompts, driven through a pty (skipped on Windows): Enter, Enter, Enter on the first
  computer; a pasted code and an address on the second.
- `setup` with flags, including a real loopback relay that is started, checked by doctor and stopped.
- The "next steps" text for the first and the second computer.
- `peerlink skill`: install, current, outdated and refresh, and refusing to overwrite someone else's skill.
- Homebrew/Scoop detection, and that `peerlink update` points at `brew upgrade` instead of running `git pull`.

To try the wizard by hand without touching your real config, give it a separate config file and `--no-start`:

```bash
python3 -m peerlink --config /tmp/demo.json setup --no-start
```

## By hand with real Claude

**Holding for approval on the recipient (receipt path).** Start the recipient session with
`claude --settings '{"crossSessionInbound":"hold"}'` and write to it with `SendMessage` from a session on the other
machine. The sending session should show a "message is being held by the recipient" notification. With
`crossSessionInbound: refuse` on the recipient you get `refused`; if nobody approves within 5 minutes, `expired`. Run
`peerlink update` on both machines first.

**Loopback on one machine (Windows PowerShell).** The relay acts as its own peer on 127.0.0.1 only; no firewall rule needed.

```powershell
$env:PEERLINK_SECRET = "temporary-test-secret-12345"
python -m peerlink up -d --bind 127.0.0.1 --advertise 127.0.0.1 --label winself --peer 127.0.0.1:7437 --interval 2
python -m peerlink who      # a "winself/<session name>" proxy should appear
# in a session: ListAgents → SendMessage "winself/<session name>" (the message comes back to that very session)
python -m peerlink down
```

The same experiment on macOS/Linux: `peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote`.
The log should show `delivered to ... from winself/...`. If it shows `could not deliver via proxy`, the proxy isn't
handling connections concurrently (the message is delivered twice and the recipient counts the second as `dropped`).

## Round trip with fake sessions

This uses your real `~/.claude/sessions` directory; if a relay is already running, port 7437 collides (pass `--port`) and
the fake sessions are visible to peers.

```bash
# 1) relay, acting as its own peer
python3 -m peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote --interval 2 &

# 2) two fake sessions (every incoming frame is written to scripts/probe.log)
python3 scripts/probe_listener.py --name LAN-PROBE &
python3 scripts/probe_listener.py --name LAN-PROBE-2 &
sleep 4

# 3) LAN-PROBE -> remote/LAN-PROBE-2 (proxy) -> relay -> LAN-PROBE-2, then the reply
python3 scripts/roundtrip_test.py

# 4) clean up
kill %1 %2 %3
```

## Re-verifying the protocol

When the Claude Code version changes, capture the wire format by running a fake peer and writing to it from a real session:

- macOS/Linux: `python3 scripts/probe_listener.py` (listens on a Unix socket)
- Windows: `python scripts\probe_listener_win.py` (listens on a named pipe, prints the incoming bytes and the sender's pid)

Incoming bytes land in `scripts/probe.log`; compare them with [PROTOCOL.md](PROTOCOL.md).

`scripts/socat_peer.py` tunnels a remote socket over TCP and registers it as a fake peer. It is one-way and requires
copying the remote token by hand; it is kept for comparison only.
