# Claude Code cross-session messaging protocol

The format described here was worked out by observation; Claude Code does not document it. Observed versions:
**2.1.296 / 2.1.321 (macOS)** and **2.1.325 (Windows, Desktop)**. The official docs only mention
`CLAUDE_CODE_MESSAGING_SOCKET`, `CLAUDE_CODE_MESSAGING_TOKEN`, and that the first line is `{"type":"auth","token":...}`.
The rest was captured with `scripts/probe_listener.py` (Windows: `probe_listener_win.py`); the control frames were read
from the 2.1.296 and 2.1.321 binaries. Re-verify whenever the Claude Code version changes.

## Session registry

Every session writes `~/.claude/sessions/<pid>.json`:

```json
{"pid":1253,"sessionId":"<uuid>","cwd":"/path","startedAt":1791528156018,
 "procStart":"Fri Oct  9 06:42:32 2026","version":"2.1.295","peerProtocol":1,
 "peerFeatures":["notify_idle","reply_across_default_dirs","artifact_yield"],
 "kind":"interactive","entrypoint":"cli","pidDomain":"darwin",
 "messagingSocketPath":"/tmp/cc-socks/1253.sock","name":"...","nameSource":"user",
 "nameSince":1791528160817,"updatedAt":1791800012039,"status":"busy","statusUpdatedAt":1791800012039}
```

Next to it sits a `<pid>.<sha256(messagingSocketPath)>.key` file: `{"peerToken":"<32 hex>", ...}`, readable only by its owner.
Unknown extra fields (`peerlinkProxy`) are ignored. `ListAgents` reads the registry, checks that the pid is alive and
that the process start time matches, probes the endpoint with a connection that sends no bytes, and shows the `status`
field as idle/busy.

Differences by operating system:

| | macOS / Linux | Windows |
|---|---|---|
| Endpoint (`messagingSocketPath`) | Unix socket `/tmp/cc-socks/<pid>.sock` | named pipe `\\.\pipe\LOCAL\cc-msg-<32 hex>` |
| Directory allow-list | `/tmp/cc-socks(-N)?`, `/private/tmp/cc-socks(-N)?`, `/run/user/<uid>/cc-socks` | none (it's a pipe name) |
| Hash in the `.key` file name | `sha256(messagingSocketPath)` | `sha256(messagingSocketPath.lower())` |
| `pidDomain` | `darwin`, `linux` | `win32:<lowercase hostname>` |
| Process start time | `procStart` = output of `TZ=UTC ps -o lstart= -p <pid>` | `procStart` = process creation FILETIME (100 ns, decimal string); the field is named `procStartFt` in the `.key` file |
| Pid of the other end | macOS `LOCAL_PEERPID`, Linux `SO_PEERCRED` | `GetNamedPipeClientProcessId` / `GetNamedPipeServerProcessId` |

On Windows, Python has no `socket.AF_UNIX`; the client opens the pipe with `CreateFileW` and the server with
`CreateNamedPipeW`. The `from` address keeps its `uds:` prefix: `uds:\\.\pipe\LOCAL\cc-msg-<hex>` (backslashes are
escaped in JSON).

## Wire format

The sender reads the token from the recipient's `.key` file, connects to the endpoint, writes two lines of
newline-delimited JSON and closes the connection. It does not wait for an ack. The format is the same on every platform.

```
{"type":"auth","token":"<recipient's peerToken>"}
{"msgV":1,"msg_id":"<uuid>","type":"user",
 "message":{"role":"user","content":"<cross-session-message from=\"uds:<sender's endpoint>\" from-session=\"<host session id>\" from-name=\"<sender name>\" from-mode=\"prompting\">\n<text>\n</cross-session-message>"},
 "priority":"next","from":"uds:<sender's endpoint>"}
```

- If the token doesn't match, the recipient silently drops the frame (no reply).
- To answer, the recipient Claude uses the `from` attribute as `to`. That is why the relay rewrites `from` and
  `from-name` on delivery so they point at the proxy on the other side.
- If the recipient sees the same `msg_id` a second time it counts it as `dropped`; the relay keeps the original `msg_id`
  and must never deliver a frame twice.

## Receipt frame (`peer_message_status`, recipient → sender)

The frame has the form `{"type":"control","action":"peer_message_status",...}` and is written like a message, after the
auth line. When the recipient session holds or drops a message it writes this to the message's `from` address. A normal
delivery produces no receipt (there is no "read" status). Read from the 2.1.296 and 2.1.321 binaries; confirmed live on
macOS, not observed on Windows.

```
{"type":"control","action":"peer_message_status","status":"held","reason":"<human-readable text>",
 "from":"uds:<recipient's endpoint>","orig_msg_id":"<sender's msg_id>","msgV":1,"msg_id":"<uuid>"}
```

| `status` | Meaning |
|---|---|
| `held` | Held until the recipient's user approves it or the setting changes (permission-mode mismatch, `crossSessionInbound: hold`) |
| `delivered` | A held message was approved and released (only ever follows `held`) |
| `denied` | The recipient's user rejected it |
| `expired` | The approval timed out (`dialogExpiry`, 5 min by default) |
| `refused` | The feature is off on the recipient, or `crossSessionInbound: refuse` |
| `dropped` | The recipient's inbox dropped it (rate limit, duplicate, loop, full queue); extra fields `drop_reason`, `dropped_msg_ids` |

The sender matches `orig_msg_id` against its last 200 sends and logs and ignores anything that doesn't match, which is
why the relay never changes `msg_id`.

### The pid constraint

The recipient records the pid of the connection that delivered the message, and when it writes the receipt it requires
the process listening on the `from` endpoint to have the **same** pid; otherwise it doesn't write (`wrong-endpoint`).
That is why the relay doesn't deliver the message itself but has the sender's proxy process do it (`peerlink_deliver`,
below). Because on macOS and Windows the pid can only be read while the connection is open, Claude Code's own client
keeps the connection open for 150 ms, and `deliver_local` also waits 150 ms before closing. How this constraint is
enforced in a real Claude on Windows has not been observed.

### Receipt path through the relay

The recipient writes the receipt to the proxy → the proxy forwards it with `POST /control` to the relay on the other
machine → that relay hands it to the original sender through the sender's local representative (the recipient's proxy).
`from` is rewritten to the recipient's proxy path, and only known fields (`status`, `status_detail`, `reason`,
`orig_msg_id`, `drop_reason`, `dropped_msg_ids`) are forwarded. Every `control` frame that isn't a receipt is ignored
and logged.

## `peerlink_deliver` (relay → proxy, peerlink-specific)

Claude Code doesn't know about this one. Instead of writing the frame to the recipient itself, the relay writes the line
`{"type":"peerlink_deliver","target_pid":N,"frame":{...}}` (after the proxy's auth line) to the proxy's endpoint. The proxy
delivers the frame to the recipient from its own process and replies `{"ok":true}` or `{"ok":false,"error":...}`. If the
proxy is unreachable the relay falls back to delivering directly (the message arrives, the receipt may not). The proxy
handles every connection on its own thread: while it waits for its own HTTP request it must still be able to serve
`peerlink_deliver`, otherwise the relay times out and the same frame is delivered twice.

## Relay HTTP endpoints (peerlink-specific)

All require `X-Peerlink-Secret` except `/health`: `GET /sessions`, `POST /deliver`, `POST /control`, `POST /shutdown`
(loopback only) and `GET /status` (the relay's own monitoring state: local address, network, how long each peer has been
UP/DOWN, watchdog counters; `peerlink who` and `doctor` display it). The relay and its proxies add an
`X-Peerlink-Label: <label>` header to their requests. If the receiving relay knows a peer with that label, it remembers
the IP the request came from as a possible address for that peer (so it can still reach the peer if its IP changed). If
the header is missing or the label is unknown, nothing is learned.

## Observed but not carried over

- `notify_when_idle` (requester → watched) and `peer_idle_notice` (watched → requester): "tell me once when this session
  goes idle". Used when `peerFeatures` contains `notify_idle`; proxies don't advertise it, so Claude never tries this
  subscription for remote sessions.
- `artifact_replies_yielded` (the `artifact_yield` feature) and `rename` (`{"action":"rename","name":...}`).
