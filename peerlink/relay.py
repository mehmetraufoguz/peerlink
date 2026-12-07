#!/usr/bin/env python3
"""
peerlink — relay that links Claude Code sessions across machines on a LAN.

One relay runs on every machine. It polls its peers for their sessions and registers a LOCAL "proxy session"
(a fake peer) for each remote session:
    ~/.claude/sessions/<proxy-pid>.json  +  /tmp/cc-socks/<proxy-pid>.sock   (macOS, Linux: Unix socket)
                                         +  \\\\.\\pipe\\LOCAL\\cc-msg-<hex>        (Windows: named pipe)
This makes remote sessions appear in ListAgents as "<label>/<name>" and lets you write to them with a plain
SendMessage. A frame that arrives at a proxy endpoint is sent over HTTP to the peer's relay, which delivers it to the
real session's endpoint (socket / pipe) using the native protocol. Replies follow the same path in reverse (the `from`
field is rewritten to the proxy path on both sides).
The receiving Claude's receipts (peer_message_status: held / denied / expired / dropped) travel the same way: the
recipient writes them to the proxy it sees as `from`, the proxy forwards them to the peer's relay, and that relay hands
them to the original sender. The recipient writes a receipt only if the process that delivered the message is the same
process that listens on the `from` socket, so the delivery is always done by that proxy.

Commands:
  peerlink up [-d] start the relay (-d: in the background, log ~/.peerlink.log)
  peerlink down    stop the relay;  peerlink restart  after a config change
  peerlink autostart on|off|status   start at login (macOS launchd, Linux systemd --user, Windows Startup folder)
  peerlink update  git pull + refresh the install + restart the relay
  peerlink setup   interactive pairing: name, pairing code, the other computer's address; starts the relay
  peerlink skill   install/refresh the Claude Code skill (~/.claude/skills/peerlink)
  peerlink peer add|rm|ls  peer machines;  peerlink label [name];  peerlink secret [--generate];  peerlink config
                   (if the relay is running, it restarts itself when the config changes)
  peerlink who     who is there: relay status, local sessions, proxies, sessions on peers  [--host HOST]
  peerlink send    macB/"Session name" "text"   one-off send without a proxy (no reply comes back)
  peerlink doctor  check the environment (python, config, relay, peers, firewall, stale proxies)
  peerlink clean   remove stale proxy records
  peerlink proxy   (internal; spawned by the relay)

Configuration: ~/.config/peerlink/config.json
  {"secret": "...", "peers": ["192.168.1.20"], "label": "macA", "port": 7437,
   "bind": "0.0.0.0", "advertise": null, "interval": 5}
CLI arguments override the file; the PEERLINK_SECRET environment variable overrides the secret field.

Self-healing (so a restart is never needed; details in the Relay class docstring): tracks changes of the local IP (Wi-Fi,
a late network), tries remembered/learned IPs when a peer is unreachable (~/.config/peerlink/state.json), detects a
return from sleep, respawns broken proxies and lets a watchdog restart a stalled monitor loop.
Status: `peerlink who` / `doctor` / GET /status.

Security: shared secret (X-Peerlink-Secret header). HTTP is plain text — use it only on a LAN you trust; put a TLS
reverse proxy in front if you want.
"""
import argparse, glob, hashlib, http.client, json, os, queue, re, secrets, shutil, signal, socket, subprocess, sys, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "0.9.0"

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Real Claude Code uses these paths as fixed values; the environment variables exist only so tests can run in isolation
# without touching the real registry (scripts/receipt_test.py).
SESS_DIR = os.environ.get("PEERLINK_SESS_DIR") or os.path.expanduser("~/.claude/sessions")
SOCK_DIR = os.environ.get("PEERLINK_SOCK_DIR") or "/tmp/cc-socks"  # Unix only; Windows uses named pipe names
PROXY_MARK = "peerlinkProxy"
PROXY_DELIVER = "peerlink_deliver"  # relay -> proxy internal frame: "deliver this frame yourself"
RECEIPT_ACTION = "peer_message_status"
RECEIPT_STATUSES = {"held", "denied", "expired", "delivered", "refused", "dropped"}
SECRET_HEADER = "X-Peerlink-Secret"
LABEL_HEADER = "X-Peerlink-Label"  # the relay/proxy making the request announces its own label; the receiver learns its IP
IPV4_RE = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
CONFIG_PATH = os.path.expanduser("~/.config/peerlink/config.json")
STATE_PATH = os.path.join(os.path.dirname(CONFIG_PATH), "state.json")  # remembered peer IPs (kept apart from the config, never edited by hand)
PID_PATH = os.path.expanduser("~/.config/peerlink/relay.pid")
LOG_PATH = os.path.expanduser("~/.peerlink.log")
LAUNCHD_LABEL = "com.peerlink"
PLIST_PATH = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PORT = 7437
HOSTNAME = socket.gethostname().split(".")[0]
CLAUDE_VERSION_TESTED = "2.1.296"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def read_json(path):
    # Claude Code records are UTF-8; on Windows open() defaults to the ANSI code page, so say so explicitly
    with open(path, encoding="utf-8-sig") as f:  # -sig: PowerShell 5.1 'Set-Content -Encoding UTF8' writes a BOM
        return json.load(f)


def write_json(path, obj, **kw):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, **kw)


def private_file(path):
    """Restrict the file to its owner. On Windows ~/.claude and ~/.config already sit in the user profile (private to the
    user via ACLs) and POSIX mode bits do nothing; just don't fail."""
    if not IS_WIN:
        os.chmod(path, 0o600)


# ---------------------------------------------------------------- platform layer
# relay.py must stay a single file (the proxy subprocess runs this file directly, see CLAUDE.md): everything that depends
# on the operating system is gathered in this section. The rest of the code uses only these interfaces:
#   IPC       ipc_endpoint(pid), ipc_listen(path) -> Listener.accept() -> Conn, ipc_connect(path, timeout) -> Conn,
#             peer_pid(conn), ipc_alive(path)       Conn: sendall / recv / settimeout / close
#   Process   pid_alive, proc_start, pid_domain, kill_pid, find_relay_pids, detached_popen_kwargs, child_popen_kwargs
#   Service   SERVICE (Launchd | Systemd | WindowsStartup | None): installed / supervised / active / install / start / stop / remove
# Transport: Unix sockets on macOS/Linux; on Windows Claude Code uses a `\\.\pipe\LOCAL\cc-msg-<hex>` named pipe.
if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _H = wintypes.HANDLE
    _INVALID = ctypes.c_void_p(-1).value
    _P = ctypes.POINTER

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL)]

    def _sig(fn, restype, *argtypes):
        fn.restype, fn.argtypes = restype, list(argtypes)

    _sig(_k32.CreateNamedPipeW, _H, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
         wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    _sig(_k32.ConnectNamedPipe, wintypes.BOOL, _H, ctypes.c_void_p)
    _sig(_k32.CreateFileW, _H, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
         wintypes.DWORD, _H)
    _sig(_k32.WaitNamedPipeW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD)
    _sig(_k32.ReadFile, wintypes.BOOL, _H, ctypes.c_void_p, wintypes.DWORD, _P(wintypes.DWORD), ctypes.c_void_p)
    _sig(_k32.WriteFile, wintypes.BOOL, _H, ctypes.c_void_p, wintypes.DWORD, _P(wintypes.DWORD), ctypes.c_void_p)
    _sig(_k32.PeekNamedPipe, wintypes.BOOL, _H, ctypes.c_void_p, wintypes.DWORD, _P(wintypes.DWORD), _P(wintypes.DWORD),
         _P(wintypes.DWORD))
    _sig(_k32.CloseHandle, wintypes.BOOL, _H)
    _sig(_k32.GetNamedPipeClientProcessId, wintypes.BOOL, _H, _P(wintypes.ULONG))
    _sig(_k32.GetNamedPipeServerProcessId, wintypes.BOOL, _H, _P(wintypes.ULONG))
    _sig(_k32.OpenProcess, _H, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _sig(_k32.GetExitCodeProcess, wintypes.BOOL, _H, _P(wintypes.DWORD))
    _sig(_k32.GetProcessTimes, wintypes.BOOL, _H, _P(wintypes.FILETIME), _P(wintypes.FILETIME), _P(wintypes.FILETIME),
         _P(wintypes.FILETIME))
    _sig(_k32.LocalFree, ctypes.c_void_p, ctypes.c_void_p)
    _sig(_adv.ConvertStringSecurityDescriptorToSecurityDescriptorW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
         _P(ctypes.c_void_p), ctypes.c_void_p)

    _ERR_BROKEN_PIPE, _ERR_PIPE_BUSY, _ERR_PIPE_CONNECTED, _ERR_NOT_CONNECTED, _ERR_NOT_FOUND = 109, 231, 535, 233, 2
    # Creating user + SYSTEM + administrators only; the default DACL would grant "Everyone: read".
    _PIPE_SDDL = "D:P(A;;GA;;;OW)(A;;GA;;;SY)(A;;GA;;;BA)"

    class _PipeConn:
        """Named pipe endpoint with a socket-like interface. recv timeouts use PeekNamedPipe polling (no overlapped I/O)."""

        def __init__(self, h, server=False):
            self.h, self.timeout, self.server, self._peer = h, None, server, None
            p = wintypes.ULONG()  # pid of the other end: the client's on the server end, the listener's on the client end
            if (_k32.GetNamedPipeClientProcessId if server else _k32.GetNamedPipeServerProcessId)(h, ctypes.byref(p)):
                self._peer = p.value

        def settimeout(self, t): self.timeout = t

        def peer_pid(self): return self._peer

        def sendall(self, data: bytes):
            view = memoryview(data)
            while len(view):
                n = wintypes.DWORD()
                buf = (ctypes.c_char * len(view)).from_buffer_copy(view)
                if not _k32.WriteFile(self.h, buf, len(view), ctypes.byref(n), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                view = view[n.value:]

        def recv(self, size: int) -> bytes:
            deadline = None if self.timeout is None else time.monotonic() + self.timeout
            while True:
                avail = wintypes.DWORD()
                if not _k32.PeekNamedPipe(self.h, None, 0, None, ctypes.byref(avail), None):
                    err = ctypes.get_last_error()
                    if err in (_ERR_BROKEN_PIPE, _ERR_NOT_CONNECTED): return b""  # the other side closed
                    raise ctypes.WinError(err)
                if avail.value:
                    buf = ctypes.create_string_buffer(min(size, avail.value)); n = wintypes.DWORD()
                    if not _k32.ReadFile(self.h, buf, len(buf), ctypes.byref(n), None):
                        err = ctypes.get_last_error()
                        if err in (_ERR_BROKEN_PIPE, _ERR_NOT_CONNECTED): return b""
                        raise ctypes.WinError(err)
                    return buf.raw[:n.value]
                if deadline is not None and time.monotonic() >= deadline: raise socket.timeout("timed out")
                time.sleep(0.005)

        def close(self):
            if self.h is not None:
                _k32.CloseHandle(self.h); self.h = None

    class _PipeListener:
        """Always keeps one pending pipe instance (opens the next as soon as a connection arrives) so clients never see
        ERROR_FILE_NOT_FOUND between instances. accept blocks in a separate thread; the main thread reads the queue with
        a timeout so that it can still receive Ctrl+C."""

        def __init__(self, path):
            self.path, self.q, self.closed = path, queue.Queue(), False
            self._sd, self._sa = ctypes.c_void_p(), None
            if _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(_PIPE_SDDL, 1, ctypes.byref(self._sd), None):
                self._sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), self._sd.value, False)
            self._pending = self._create(first=True)
            threading.Thread(target=self._loop, daemon=True).start()

        def _create(self, first=False):
            # FIRST_PIPE_INSTANCE (0x80000): fail if another process already claimed this name
            # PIPE_REJECT_REMOTE_CLIENTS (0x8): the pipe must not be reachable over the network (SMB)
            h = _k32.CreateNamedPipeW(self.path, 3 | (0x00080000 if first else 0), 0x8, 255, 65536, 65536, 0,
                                      ctypes.byref(self._sa) if self._sa else None)
            if h in (None, _INVALID): raise ctypes.WinError(ctypes.get_last_error())
            return h

        def _loop(self):
            while not self.closed:
                h = self._pending
                ok = _k32.ConnectNamedPipe(h, None) or ctypes.get_last_error() == _ERR_PIPE_CONNECTED
                if self.closed:
                    _k32.CloseHandle(h); return
                try: self._pending = self._create()
                except OSError as e:
                    log("could not open pipe instance:", e); time.sleep(1); self._pending = self._create()
                if ok: self.q.put(_PipeConn(h, server=True))
                else: _k32.CloseHandle(h)

        def accept(self):
            while True:
                if self.closed: raise OSError("listener closed")
                try: return self.q.get(timeout=0.5)
                except queue.Empty: pass

        def close(self):
            self.closed = True  # the pending instance goes away with the daemon thread when the process exits

    def ipc_endpoint(pid=None):
        return r"\\.\pipe\LOCAL\cc-msg-" + secrets.token_hex(16)  # Claude Code also uses 32 random hex characters

    def ipc_listen(path): return _PipeListener(path)

    def ipc_connect(path, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            h = _k32.CreateFileW(path, 0xC0000000, 0, None, 3, 0, None)  # GENERIC_READ|WRITE, OPEN_EXISTING
            if h not in (None, _INVALID): return _PipeConn(h)
            err = ctypes.get_last_error()
            if err == _ERR_NOT_FOUND: raise FileNotFoundError(f"no such pipe: {path}")
            if err != _ERR_PIPE_BUSY: raise ctypes.WinError(err)
            left = int((deadline - time.monotonic()) * 1000)
            if left <= 0: raise socket.timeout(f"pipe busy: {path}")
            _k32.WaitNamedPipeW(path, min(left, 1000))

    def peer_pid(conn): return conn.peer_pid()

    def ipc_alive(path) -> bool:
        return True  # a pipe has no file; probing by connecting would use up the listener's pipe instance, so it is not probed

    def pid_alive(pid: int) -> bool:
        # os.kill(pid, 0) TERMINATES the process on Windows (TerminateProcess); use OpenProcess instead.
        h = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h in (None, _INVALID): return ctypes.get_last_error() == 5  # access denied = the process exists
        try:
            code = wintypes.DWORD()
            return bool(_k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            _k32.CloseHandle(h)

    def proc_start(pid: int) -> str:
        """Windows: process creation time as a decimal FILETIME (100 ns) string, the same form Claude Code's registry uses."""
        h = _k32.OpenProcess(0x1000, False, pid)
        if h in (None, _INVALID): return ""
        try:
            c, e, k, u = (wintypes.FILETIME() for _ in range(4))
            if not _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)): return ""
            return str((c.dwHighDateTime << 32) | c.dwLowDateTime)
        finally:
            _k32.CloseHandle(h)

    def pid_domain() -> str: return "win32:" + socket.gethostname().lower()

    def kill_pid(pid: int):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)  # /T: children too

    def find_relay_pids():
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\\.exe$' -and "
              "$_.CommandLine -match '(relay\\.py|-m peerlink).* up' -and $_.ProcessId -ne %d } | "
              "ForEach-Object { $_.ProcessId }" % os.getpid())
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.split()
        return [int(x) for x in out if x.isdigit()]

    _CREATE_NO_WINDOW, _DETACHED, _NEW_GROUP = 0x08000000, 0x00000008, 0x00000200

    def child_popen_kwargs():
        """The relay's proxy children: open no window, let their output flow into the relay's log."""
        kw = {"creationflags": _CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
        try: sys.stdout.fileno(); kw.update(stdout=sys.stdout, stderr=subprocess.STDOUT)
        except (AttributeError, OSError, ValueError): pass
        return kw

    def detached_popen_kwargs():
        """`up -d`: independent of the console and of the parent process's lifetime."""
        return {"creationflags": _DETACHED | _NEW_GROUP, "stdin": subprocess.DEVNULL}

else:
    import struct

    class _SockListener:
        def __init__(self, path):
            self.path = path
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try: os.unlink(path)
            except FileNotFoundError: pass
            self.srv.bind(path); os.chmod(path, 0o600); self.srv.listen(16)

        def accept(self):
            conn, _ = self.srv.accept(); return conn

        def close(self):
            self.srv.close()
            try: os.unlink(self.path)
            except OSError: pass

    def ipc_endpoint(pid=None): return f"{SOCK_DIR}/{pid or os.getpid()}.sock"

    def ipc_listen(path): return _SockListener(path)

    def ipc_connect(path, timeout=5):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(timeout)
        try: s.connect(path)
        except BaseException: s.close(); raise
        return s

    def ipc_alive(path) -> bool:
        """Is the listener still accepting: the socket file hasn't been deleted (e.g. by a /tmp cleanup) and a connection succeeds."""
        try: ipc_connect(path, 2).close(); return True
        except OSError: return False

    def peer_pid(conn):
        """pid of the process at the other end of a connected Unix socket (macOS LOCAL_PEERPID, Linux SO_PEERCRED); None if unavailable."""
        try:
            if IS_MAC: return struct.unpack("i", conn.getsockopt(0, 2, 4))[0]
            return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, 17, 12))[0]
        except (OSError, struct.error):
            return None

    def pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0); return True
        except PermissionError:
            return True  # another user's process
        except OSError:
            return False

    def proc_start(pid: int) -> str:
        return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                              env={**os.environ, "TZ": "UTC"}).stdout.strip()

    def pid_domain() -> str: return "darwin" if IS_MAC else "linux"

    def kill_pid(pid: int): os.kill(pid, signal.SIGTERM)

    def find_relay_pids():
        out = subprocess.run(["pgrep", "-f", "relay.py up"], capture_output=True, text=True).stdout.split()
        return [int(x) for x in out if x.isdigit() and int(x) != os.getpid()]

    def child_popen_kwargs(): return {}

    def detached_popen_kwargs(): return {"stdin": subprocess.DEVNULL, "start_new_session": True}


NOREPLY_PATH = (r"\\.\pipe\LOCAL\cc-msg-peerlink-noreply" if IS_WIN else f"{SOCK_DIR}/peerlink-noreply.sock")
KEY_START_FIELD = "procStartFt" if IS_WIN else "procStart"  # name of the process-start field in the .key file


def same_endpoint(a, b):
    """Compare endpoint names (Windows pipe names are case-insensitive)."""
    return (a or "").lower() == (b or "").lower() if IS_WIN else a == b


def install_term_handlers(fn):
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK exists only on Windows (Ctrl+Break, console close)
        sig = getattr(signal, name, None)
        if sig is not None: signal.signal(sig, fn)


# ---------------------------------------------------------------- config
def load_config(path=None):
    p = path or CONFIG_PATH
    try:
        return read_json(p)
    except FileNotFoundError:
        return {}
    except Exception as e:
        sys.exit(f"could not read config ({p}): {e}")


def resolve(a, cfg, key, default=None, env=None):
    v = getattr(a, key, None)
    if v not in (None, [], False):
        return v
    if env and os.environ.get(env):
        return os.environ[env]
    return cfg.get(key, default)


# ---------------------------------------------------------------- registry helpers
def local_sessions(include_proxies=False):
    out = []
    for p in glob.glob(f"{SESS_DIR}/*.json"):
        try:
            r = read_json(p)
        except Exception:
            continue
        if not pid_alive(int(r.get("pid", 0))):
            continue
        if not include_proxies and r.get(PROXY_MARK):
            continue
        out.append({"pid": r["pid"], "name": r.get("name") or f"session-{r['pid']}", "status": r.get("status"),
                    "cwd": r.get("cwd"), "kind": r.get("kind"), "sock": r.get("messagingSocketPath"),
                    "sessionId": r.get("sessionId"), "proxy": r.get(PROXY_MARK)})
    return out


def remove_session_files(pid: int) -> int:
    """Delete a (proxy) session's registry + key (+ socket on Unix) files. On Windows a process ended with TerminateProcess
    cannot clean up after itself, so the relay deletes them for it. Returns the number of files deleted."""
    reg = f"{SESS_DIR}/{pid}.json"
    try: sock = read_json(reg).get("messagingSocketPath")
    except Exception: sock = None
    files = [reg] + ([key_path_for(pid, sock)] if sock else []) + ([sock] if sock and not IS_WIN else [])
    n = 0
    for f in files:
        try: os.unlink(f); n += 1
        except OSError: pass
    return n


def key_path_for(pid: int, sock_path: str) -> str:
    # On Windows Claude Code derives the key file name from the sha256 of the lowercased pipe path (observed)
    ident = sock_path.lower() if IS_WIN else sock_path
    return f"{SESS_DIR}/{pid}.{hashlib.sha256(ident.encode()).hexdigest()}.key"


def read_token(pid: int, sock_path: str) -> str:
    return read_json(key_path_for(pid, sock_path))["peerToken"]


def deliver_local(target: dict, frame: dict):
    """Native delivery: auth line + frame, written to the recipient's endpoint (Unix socket / named pipe)."""
    token = read_token(target["pid"], target["sock"])
    s = ipc_connect(target["sock"], 5)
    try:
        s.sendall((json.dumps({"type": "auth", "token": token}) + "\n" + json.dumps(frame) + "\n").encode())
        # The recipient can read the connecting process's pid (macOS LOCAL_PEERPID, Windows GetNamedPipeClientProcessId) only
        # while the connection is open; Claude Code's own client keeps it open for 150 ms for that reason. If we close early
        # the pid can't be read, and the recipient's receipt/reply check sometimes happens and sometimes doesn't (timing).
        if IS_MAC or IS_WIN: time.sleep(0.15)
    finally:
        s.close()


def make_frame(content: str, from_path: str, msg_id=None):
    return {"msgV": 1, "msg_id": msg_id or str(uuid.uuid4()), "type": "user",
            "message": {"role": "user", "content": content}, "priority": "next", "from": f"uds:{from_path}"}


def wrap_content(text: str, from_path: str, from_name: str, from_session="peerlink") -> str:
    return (f'<cross-session-message from="uds:{from_path}" from-session="{from_session}" '
            f'from-name="{from_name}" from-mode="prompting">\n{text}\n</cross-session-message>')


def rewrite_from(content: str, new_from_path: str, new_from_name: str) -> str:
    # lambda: so the replacement string isn't interpreted as regex escapes (Windows pipe paths contain backslashes: \\.\pipe\...)
    content = re.sub(r'from="uds:[^"]*"', lambda _: f'from="uds:{new_from_path}"', content, count=1)
    content = re.sub(r'from-name="[^"]*"', lambda _: f'from-name="{new_from_name}"', content, count=1)
    return content


class ProxyRefused(Exception):
    pass


def deliver_via_proxy(px: dict, target_pid: int, frame: dict, timeout=8):
    """Have the proxy process that holds the sender's `from` address (the proxy socket) deliver the frame.

    When the recipient Claude writes a receipt/reply to `from`, it requires the pid of the connection that brought it the
    message to equal the pid listening on the `from` socket (expectPeerPid; on a mismatch it refuses with "wrong-endpoint").
    If the relay process did the delivery, the listening proxy and the connecting relay would have different pids and the
    receipts would be rejected. Raises ProxyRefused if the proxy returns {"ok": false} (not retried); a connection or
    timeout error is an OSError."""
    token = read_token(px["pid"], px["sock"])
    s = ipc_connect(px["sock"], timeout); s.settimeout(timeout)
    try:
        s.sendall((json.dumps({"type": "auth", "token": token}) + "\n" +
                   json.dumps({"type": PROXY_DELIVER, "target_pid": target_pid, "frame": frame}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk: raise OSError("proxy closed without replying")
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    finally:
        s.close()
    if not r.get("ok"): raise ProxyRefused(r.get("error", "proxy did not deliver"))


def sanitize_receipt(f):
    """Keep only the known fields of the recipient Claude's `peer_message_status` frame; forward nothing else."""
    if not isinstance(f, dict) or f.get("action") != RECEIPT_ACTION or f.get("status") not in RECEIPT_STATUSES:
        return None
    out = {"action": RECEIPT_ACTION, "status": f["status"]}
    for k in ("status_detail", "reason", "orig_msg_id", "drop_reason"):
        if isinstance(f.get(k), str): out[k] = f[k][:500]
    if isinstance(f.get("dropped_msg_ids"), list):
        out["dropped_msg_ids"] = [x[:100] for x in f["dropped_msg_ids"] if isinstance(x, str)][:50]
    return out


def find_session(sessions, needle: str):
    needle_l = needle.lower()
    exact = [s for s in sessions if s["name"].lower() == needle_l or str(s["pid"]) == needle]
    if exact: return exact[0]
    part = [s for s in sessions if needle_l in s["name"].lower()]
    return part[0] if len(part) == 1 else None


# ---------------------------------------------------------------- HTTP client
def http_json(host, port, secret, method, path, body=None, timeout=5, ident=None):
    """ident: this machine's label; the peer relay maps the IP the request came from to this label and remembers it (see Relay.learn)."""
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    headers = {SECRET_HEADER: secret, "Content-Type": "application/json"}
    if ident and ident.isascii(): headers[LABEL_HEADER] = ident  # headers are latin-1; a non-ASCII label is not sent
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse(); raw = r.read()
    if r.status >= 300: raise RuntimeError(f"{host}:{port}{path} -> {r.status} {raw[:200]!r}")
    return json.loads(raw or b"{}")


def split_host(h, default_port):
    host, _, port = h.partition(":")
    return host, int(port or default_port)


def detect_local_ip(toward=None):
    """The IPv4 address this machine currently uses to reach `toward` (the default route if None); None if there is no network.
    A UDP connect sends no packet, it only makes the OS pick a route; the result changes when the network does."""
    for dest in ([toward] if toward and IPV4_RE.fullmatch(toward) else []) + ["10.255.255.255"]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((dest, 1)); ip = s.getsockname()[0]
        except OSError:
            continue
        if not ip.startswith("127.") and ip != "0.0.0.0": return ip
    return None


def fmt_dur(sec):
    sec = int(sec)
    if sec < 90: return f"{sec}s"
    if sec < 5400: return f"{sec // 60}m"
    return f"{sec // 3600}h {sec % 3600 // 60}m"


# ---------------------------------------------------------------- proxy (fake peer) process
class FakePeer:
    """Registers in the local registry as a fake session and yields the frames that arrive on its socket."""

    def __init__(self, name: str, extra: dict):
        self.pid = os.getpid()
        self.sock_path = ipc_endpoint(self.pid)
        self.reg_path = f"{SESS_DIR}/{self.pid}.json"
        self.key_path = key_path_for(self.pid, self.sock_path)
        ps = proc_start(self.pid); now = int(time.time() * 1000)
        self.token = secrets.token_hex(16)
        self.registry = {"pid": self.pid, "sessionId": str(uuid.uuid4()), "cwd": os.getcwd(), "startedAt": now,
                         "procStart": ps, "version": CLAUDE_VERSION_TESTED, "peerProtocol": 1,
                         "peerFeatures": ["reply_across_default_dirs"], "kind": "interactive", "entrypoint": "cli",
                         "pidDomain": pid_domain(), "messagingSocketPath": self.sock_path, "name": name,
                         "nameSource": "user", "nameSince": now, "status": "idle", "updatedAt": now,
                         "statusUpdatedAt": now, PROXY_MARK: extra}
        self.srv = ipc_listen(self.sock_path)
        write_json(self.key_path, {"peerToken": self.token, KEY_START_FIELD: ps, "pidDomain": pid_domain()})
        private_file(self.key_path)
        write_json(self.reg_path, self.registry)

    def set_status(self, status):
        if self.registry.get("status") != status:
            self.registry["status"] = status
            self.registry["statusUpdatedAt"] = self.registry["updatedAt"] = int(time.time() * 1000)
            write_json(self.reg_path, self.registry)

    def cleanup(self):
        self.srv.close()  # Unix: also deletes the socket file
        for p in (self.key_path, self.reg_path):
            try: os.unlink(p)
            except FileNotFoundError: pass

    def serve(self, handle):
        """Call handle(frame, conn) for every authenticated frame. Each connection runs in its own thread: while the proxy
        waits for its own HTTP request (forward_user, up to 15 s) it must also be able to look at the relay's PROXY_DELIVER
        request; otherwise the relay times out and falls back to direct delivery, and the proxy would later deliver the
        same frame a second time (the recipient Claude counts the repeat as "dropped"). conn stays open until the
        connection closes; it is used to write the reply to the relay's internal frame."""
        def conn_loop(conn):
            conn.settimeout(5)
            buf, authed = b"", False
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk: break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip(): continue
                        try: obj = json.loads(line)
                        except Exception: continue
                        if obj.get("type") == "auth":
                            authed = obj.get("token") == self.token
                            if not authed: log("proxy: bad token, dropping connection"); return
                            continue
                        if authed: handle(obj, conn)
            except (socket.timeout, OSError):
                pass
            finally:
                conn.close()
        while True:
            threading.Thread(target=conn_loop, args=(self.srv.accept(),), daemon=True).start()


def cmd_proxy(a):
    """Local fake peer for a remote session (a.remote_host, a.remote_pid). Forwards the frames it receives to the peer relay."""
    a.secret = a.secret or os.environ.get("PEERLINK_SECRET") or sys.exit("proxy: no secret (PEERLINK_SECRET)")
    peer = FakePeer(a.name, {"host": a.remote_host, "port": a.remote_port, "remotePid": a.remote_pid,
                             "remoteName": a.remote_name, "label": a.remote_label})
    def bye(*_):
        peer.cleanup()
        if threading.current_thread() is not threading.main_thread(): os._exit(0)  # from the mirror thread: sys.exit would not end the process
        sys.exit(0)
    install_term_handlers(bye)
    log(f"proxy up: '{a.name}' pid={peer.pid} -> {a.remote_host}:{a.remote_port} pid {a.remote_pid}")

    def mirror():
        misses = 0
        while True:
            try:
                st = http_json(a.remote_host, a.remote_port, a.secret, "GET", "/sessions", ident=a.label)
                me = next((s for s in st["sessions"] if s["pid"] == a.remote_pid), None)
                if me is None: log("remote session gone, exiting"); bye()
                peer.set_status(me.get("status") or "idle"); misses = 0
            except SystemExit:
                raise
            except Exception as e:
                misses += 1
                if misses in (1, 12): log("mirror:", e)
                if misses >= 60: log("remote relay unreachable for too long, exiting"); bye()
            time.sleep(a.interval)
    threading.Thread(target=mirror, daemon=True).start()

    def origin_of(sender_sock):
        sender = next((s for s in local_sessions() if same_endpoint(s["sock"], sender_sock)), None)
        return {"host": a.local_host, "port": a.local_port, "pid": sender["pid"] if sender else None,
                "name": sender["name"] if sender else "unknown", "label": a.label}

    def forward_user(frame):
        content = frame["message"]["content"]
        m = re.search(r'from="uds:([^"]+)"', content)
        body = {"to_pid": a.remote_pid, "content": content, "msg_id": frame.get("msg_id"),
                "origin": origin_of(m.group(1) if m else frame.get("from", "").removeprefix("uds:"))}
        r = http_json(a.remote_host, a.remote_port, a.secret, "POST", "/deliver", body, timeout=15, ident=a.label)
        log(f"forwarded {str(frame.get('msg_id', '?'))[:8]} from '{body['origin']['name']}' -> remote pid {a.remote_pid}: {r}")

    def forward_receipt(frame):
        """The real recipient Claude's receipt (peer_message_status: held/denied/expired/dropped/delivered) arrives on this
        proxy's socket; it is forwarded to the peer relay so that it reaches the original sender."""
        f = sanitize_receipt(frame)
        if f is None:
            log(f"control frame ignored: action={frame.get('action')!r} status={frame.get('status')!r}"); return
        body = {"to_pid": a.remote_pid, "frame": f, "origin": origin_of(str(frame.get("from", "")).removeprefix("uds:"))}
        r = http_json(a.remote_host, a.remote_port, a.secret, "POST", "/control", body, timeout=15, ident=a.label)
        log(f"receipt {f['status']} for {f.get('orig_msg_id', '?')[:8]} from '{body['origin']['name']}' -> remote pid {a.remote_pid}: {r}")

    def deliver_for_relay(req, conn):
        """The relay has us deliver the frame: the connecting process and the process listening on the `from` socket must share one pid."""
        try:
            target = next((s for s in local_sessions() if s["pid"] == req.get("target_pid")), None)
            if not target: raise RuntimeError("target session not found")
            deliver_local(target, req["frame"])
            reply = {"ok": True}
        except Exception as e:
            reply = {"ok": False, "error": str(e)}
        try: conn.sendall((json.dumps(reply) + "\n").encode())
        except OSError: pass

    def handle(frame, conn):
        try:
            t = frame.get("type")
            if t == PROXY_DELIVER: deliver_for_relay(frame, conn)
            elif t == "control": forward_receipt(frame)
            elif t == "user": forward_user(frame)
            else: log(f"unknown frame type ignored: {t!r}")
        except Exception as e:
            log("forward failed:", e)

    peer.serve(handle)


# ---------------------------------------------------------------- relay
class PeerState:
    """Tracked state of a peer from the config. Connection order: the last working address (sticky), the config entry
    (name/IP), then remembered IPs and IPs learned from the peer's own requests. So the peer stays reachable even if its
    mDNS name doesn't resolve or its IP changes."""
    MAX_IPS = 3

    def __init__(self, entry, default_port):
        self.entry = entry
        self.host, self.port = split_host(entry, default_port)
        self.label = None      # the peer's label (from the first successful reply or from the state file)
        self.addr = None       # the host that works right now; we switch to another only once it stops working
        self.ips = []          # known IPv4 addresses, newest first
        self.up = None         # None: not tried yet
        self.since = time.time()
        self.fails = 0
        self.err = ""
        self.next_try = 0.0
        self.last_note = 0.0
        self.ip_checked = 0.0

    def remember_ip(self, ip):
        if not ip or not IPV4_RE.fullmatch(ip) or self.ips[:1] == [ip]: return False
        self.ips = ([ip] + [x for x in self.ips if x != ip])[:self.MAX_IPS]
        return True

    def candidates(self, extra=()):
        out = []
        for h in (self.addr, self.host, *self.ips, *extra):
            if h and h not in out: out.append(h)
        return out


class Relay:
    """The relay monitors and repairs itself (so situations that used to need `peerlink restart` fix themselves):
      - when the local IP changes (Wi-Fi switch, late network) advertise is updated and proxies are rebuilt;
      - if a peer is unreachable, remembered/learned IPs are tried; when the working address changes proxies are moved;
      - a return from sleep/suspend is detected and peers are polled again without waiting;
      - proxies whose socket or record was deleted, or that stop responding, are respawned;
      - the monitor loop doesn't die on errors, and if it stalls the watchdog starts a new one."""
    PROXY_GRACE = 10.0    # time (s) a new proxy gets to open its socket
    WATCH_EVERY = 15.0    # how often (s) the watchdog looks
    STALL_LIMIT = None    # the loop counts as stalled if it makes no progress for this many s (None: max(90, 20 x interval))

    def __init__(self, a):
        self.a = a
        self.proxies = {}       # (label, remote pid) -> Popen
        self.proxy_info = {}    # same key -> {"t": birth time, "bad": consecutive failed checks}
        self.lock = threading.Lock()
        pinned = getattr(a, "advertise_pinned", None)
        self.pinned = bool(getattr(a, "advertise", None)) if pinned is None else pinned  # an address given by hand is not monitored
        self.peers = [PeerState(h, a.port) for h in a.peer]
        self.unclaimed = {}     # {label: ip} learned from requests by peers whose label isn't known yet
        self.state_path = getattr(a, "state_path", None)
        self.saved = None
        self.net_up = None      # None: not checked yet, True/False: a local address exists / doesn't
        self.clock = time.time  # wall clock (to detect sleep/suspend); tests may replace it
        self.started = time.time()
        self.beat = time.monotonic()
        self.gen = 0            # monitor-loop generation: when the watchdog starts a new loop, the old one exits by itself
        self.wakes = 0
        self.restarts = 0
        self.load_state()

    @staticmethod
    def proxy_name(label, remote_name):
        return f"{label}/{remote_name}"

    # ------------------------------------------------ persistent state (peers' labels and known IPs)
    def load_state(self):
        if not self.state_path: return
        try: st = read_json(self.state_path).get("peers", {})
        except Exception: return
        for p in self.peers:
            s = st.get(p.entry) or {}
            if isinstance(s.get("label"), str): p.label = s["label"]
            for ip in reversed(s.get("ips") or []): p.remember_ip(ip)

    def save_state(self):
        if not self.state_path: return
        snap = {"peers": {p.entry: {"label": p.label, "ips": p.ips} for p in self.peers if p.label or p.ips}}
        if snap == self.saved: return
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            write_json(self.state_path, snap, indent=2); self.saved = snap
        except OSError as e:
            log("could not write state:", e)

    def learn(self, label, ip):
        """Learn the address that a peer knowing the shared secret calls from: if the peer's IP changed and the address in the
        config is no longer valid (DHCP, network change), the peer can still be reached at this one. It is enough that the
        peer's own polling works, even if traffic only flows one way."""
        if not label or not ip or not IPV4_RE.fullmatch(ip): return
        hit = False
        for p in self.peers:
            if p.label == label:
                hit = True
                if p.remember_ip(ip): self.save_state()
        if not hit: self.unclaimed[label] = ip

    def addr_for(self, label):
        for p in self.peers:
            if p.label == label and p.addr: return p.addr, p.port
        return None

    # ------------------------------------------------ proxy lifecycle
    def ensure_proxy(self, host, port, remote_pid, remote_name, label):
        # Key (label, remote pid): one proxy even if the same peer is reached via different addresses (IP, hostname, loopback).
        key = (label, remote_pid)
        with self.lock:
            p = self.proxies.get(key)
            if p and p.poll() is None: return
            cmd = [sys.executable, os.path.abspath(__file__), "proxy", "--name", self.proxy_name(label, remote_name),
                   "--remote-host", host, "--remote-port", str(port), "--remote-pid", str(remote_pid),
                   "--remote-name", remote_name, "--remote-label", label,
                   "--local-host", self.a.advertise, "--local-port", str(self.a.port), "--label", self.a.label,
                   "--interval", str(self.a.interval)]
            # the secret goes in an environment variable, not on the command line (so it doesn't show in ps)
            self.proxies[key] = subprocess.Popen(cmd, env={**os.environ, "PEERLINK_SECRET": self.a.secret,
                                                           "PYTHONIOENCODING": "utf-8"}, **child_popen_kwargs())
            self.proxy_info[key] = {"t": time.time(), "bad": 0}
            log(f"spawned proxy for {label}/{remote_name} (remote pid {remote_pid})")

    @staticmethod
    def stop_proxy(p):
        """Stop the proxy process and delete its record files (on Windows terminate is a hard kill, so the proxy can't clean up itself)."""
        p.terminate()
        try: p.wait(timeout=3)
        except subprocess.TimeoutExpired: p.kill()
        remove_session_files(p.pid)

    def drop_proxy(self, key):
        """Called with the lock held."""
        p = self.proxies.pop(key, None)
        self.proxy_info.pop(key, None)
        if p: self.stop_proxy(p)

    def stop_all_proxies(self):
        with self.lock:
            for key in list(self.proxies): self.drop_proxy(key)

    def recycle(self, why, label=None):
        """Stop proxies (only those of peer `label`, or all of them); the next poll respawns them with current information."""
        with self.lock:
            keys = [k for k in self.proxies if label is None or k[0] == label]
            for k in keys: self.drop_proxy(k)
        if keys: log(f"rebuilding {len(keys)} proxies ({why})")

    def proxy_sock_for(self, label, remote_pid):
        for s in local_sessions(include_proxies=True):
            pr = s.get("proxy")
            if pr and pr.get("label") == label and pr.get("remotePid") == remote_pid:
                return s
        return None

    @staticmethod
    def proxy_fault(pid):
        """If the proxy process is alive but its endpoint is broken, return the reason (record/key/socket deleted, listener not responding)."""
        try: sock = read_json(f"{SESS_DIR}/{pid}.json").get("messagingSocketPath")
        except FileNotFoundError: return "session record deleted"
        except Exception as e: return f"session record unreadable ({e.__class__.__name__})"
        if not sock: return None
        if not os.path.exists(key_path_for(pid, sock)): return "key file deleted"
        if not ipc_alive(sock): return "endpoint not responding"
        return None

    def verify_proxies(self):
        now = time.time()
        with self.lock: items = list(self.proxies.items())
        for key, p in items:
            info = self.proxy_info.get(key)
            if p.poll() is not None or not info or now - info["t"] < self.PROXY_GRACE: continue  # ensure_proxy respawns dead ones
            why = self.proxy_fault(p.pid)
            info["bad"] = info["bad"] + 1 if why else 0
            if info["bad"] >= 2:  # don't trust a one-off read error (half-written record)
                log(f"proxy {key[0]}/{key[1]} broken ({why}); rebuilding")
                with self.lock:
                    if self.proxies.get(key) is p: self.drop_proxy(key)

    # ------------------------------------------------ network and peer monitoring
    def check_network(self):
        """Watch the local IP (unless `advertise` was given by hand). If the network arrives late or changes, proxies are rebuilt with the new address."""
        if self.pinned: return
        toward = next((p.addr for p in self.peers if p.up and p.addr), None)
        ip = detect_local_ip(toward)
        if ip is None:
            if self.net_up is not False: log("no network (no local address found); will carry on by itself once the network is back")
            self.net_up = False
            return
        if self.net_up is False: log(f"network is back: {ip}")
        self.net_up = True
        if ip != self.a.advertise:
            log(f"local address changed: {self.a.advertise} -> {ip}")
            self.a.advertise = ip
            self.recycle("local address changed")

    def poll_peer(self, p):
        if time.time() < p.next_try: return
        extra = [ip for lbl, ip in self.unclaimed.items() if p.label is None and not any(q.label == lbl for q in self.peers)]
        err = None
        for addr in p.candidates(extra)[:4]:
            try:
                r = http_json(addr, p.port, self.a.secret, "GET", "/sessions", timeout=3, ident=self.a.label)
                if not isinstance(r.get("sessions"), list): raise ValueError("unexpected reply")
                break
            except Exception as e:
                err = e
        else:
            return self.peer_down(p, err)
        self.peer_up(p, addr, r)

    def peer_down(self, p, err):
        now = time.time()
        msg = (str(err) or err.__class__.__name__) if err else "no address"
        who = f"{p.entry}" + (f" ({p.label})" if p.label else "")
        if p.up is not False:
            log(f"peer {who} unreachable: {msg}"); p.since = now; p.last_note = now
        elif now - p.last_note > 600:
            log(f"peer {who} unreachable for {fmt_dur(now - p.since)}: {msg}"); p.last_note = now
        p.up = False; p.fails += 1; p.err = msg
        p.next_try = now + min(self.a.interval * 2 ** min(p.fails - 1, 3), max(15.0, self.a.interval))  # 1,2,4,8 x interval; at most ~15 s

    def peer_up(self, p, addr, r):
        now = time.time()
        label = r.get("label") or p.host
        if p.up is False: log(f"peer {p.entry} ({label}) reachable again: {addr} (after {fmt_dur(now - p.since)})")
        elif p.up is None: log(f"peer {p.entry} ({label}) reachable: {addr}")
        if p.up is not True: p.since = now
        if p.label and label != p.label:
            log(f"warning: peer {p.entry} label changed: {p.label} -> {label} (the address may now belong to another machine)")
        if p.addr and addr != p.addr:
            log(f"peer {label}: working address {p.addr} -> {addr}")
            self.recycle(f"{label} address changed", label=label)
        went_up = p.up is not True
        p.label, p.addr, p.up, p.fails, p.err, p.next_try = label, addr, True, 0, "", 0.0
        self.unclaimed.pop(label, None)
        if not IPV4_RE.fullmatch(addr) and (went_up or not p.ips or now - p.ip_checked > 300):
            p.ip_checked = now  # name resolution worked this round; keep the resolved IP in case the name stops resolving someday
            try: p.remember_ip(socket.gethostbyname(addr))
            except OSError: pass
        elif IPV4_RE.fullmatch(addr): p.remember_ip(addr)
        self.save_state()
        live = set()
        for s in r["sessions"]:
            if not isinstance(s, dict) or "pid" not in s or "name" not in s: continue
            live.add((label, s["pid"]))
            self.ensure_proxy(addr, p.port, s["pid"], s["name"], label)
        with self.lock:
            for key in [k for k in self.proxies if k[0] == label and k not in live]:
                self.drop_proxy(key); log(f"removed proxy {key}")

    def tick(self):
        self.check_network()
        self.verify_proxies()
        for p in self.peers:
            try: self.poll_peer(p)
            except Exception as e:  # one peer's bad reply must not kill the other peers or the loop
                log(f"polling peer {p.entry} failed: {e.__class__.__name__}: {e}")

    def on_wake(self, gap):
        self.wakes += 1
        log(f"return from sleep/suspend detected (~{fmt_dur(gap)}); polling peers again right away")
        for p in self.peers: p.next_try = 0.0

    def reconcile(self, gen=None):
        """The monitor loop. During sleep the monotonic clock stops but the wall clock keeps running; waking much later than
        one `interval` of sleep should take means the machine slept (or the process was suspended)."""
        gen = self.gen if gen is None else gen
        while gen == self.gen:
            try: self.tick()
            except Exception as e:
                log(f"monitor round failed, carrying on: {e.__class__.__name__}: {e}")
            self.beat = time.monotonic()
            t0 = self.clock()
            time.sleep(self.a.interval)
            gap = self.clock() - t0 - self.a.interval
            if gap > max(20.0, self.a.interval * 3): self.on_wake(gap)

    def watchdog(self):
        """If the monitor loop stalls (e.g. a name lookup that never answers) start a new one; the old one, when it wakes, sees its generation has passed and exits."""
        limit = self.STALL_LIMIT or max(90.0, self.a.interval * 20)
        while True:
            time.sleep(self.WATCH_EVERY)
            stalled = time.monotonic() - self.beat
            if stalled > limit:
                self.restarts += 1
                log(f"monitor loop has made no progress for {fmt_dur(stalled)}; restarting it")
                self.gen += 1; self.beat = time.monotonic()
                threading.Thread(target=self.reconcile, args=(self.gen,), daemon=True).start()

    def status(self):
        now = time.time()
        return {"label": self.a.label, "version": __version__, "uptime": int(now - self.started),
                "advertise": self.a.advertise, "advertise_auto": not self.pinned, "network": self.net_up,
                "tick_age": round(time.monotonic() - self.beat, 1), "wakes": self.wakes, "restarts": self.restarts,
                "proxies": len(self.proxies),
                "peers": [{"entry": p.entry, "label": p.label, "addr": p.addr, "up": p.up, "since": int(now - p.since),
                           "fails": p.fails, "error": p.err, "ips": p.ips} for p in self.peers]}

    # ------------------------------------------------ delivery
    def reply_origin(self, o, observed=None):
        """The local representative of the remote sender: (from path, from name, proxy session | None). The recipient Claude
        writes its reply and receipts to this path; if there is no proxy yet (not spawned) a dummy path with no reply route
        is used. If a proxy is needed it connects to the peer via the known working address, otherwise via the address the
        sender reported (or, when that is loopback/empty, the address the request came from)."""
        px = None
        if o.get("pid") is not None and o.get("host"):
            label = o.get("label", o["host"])
            host, port = self.addr_for(label) or (o["host"], o["port"])
            if observed and (host.startswith("127.") or host in ("0.0.0.0", "localhost")) and not observed.startswith("127."):
                host = observed
            self.ensure_proxy(host, port, o["pid"], o["name"], label)
            for _ in range(30):
                px = self.proxy_sock_for(label, o["pid"])
                if px: break
                time.sleep(0.1)
        from_path = px["sock"] if px else NOREPLY_PATH
        from_name = self.proxy_name(o.get("label", o.get("host") or "remote"), o["name"])
        return from_path, from_name, px

    @staticmethod
    def hand_over(target, px, frame):
        """Pass the frame to the recipient session. If possible the proxy process that holds the `from` socket does the
        connecting (see deliver_via_proxy); if the proxy is unreachable it is delivered directly (the message goes through,
        but the recipient's receipts may be rejected)."""
        if px:
            try:
                return deliver_via_proxy(px, target["pid"], frame)
            except ProxyRefused:
                raise
            except Exception as e:
                log(f"could not deliver via proxy ({e}); delivering directly, receipts may not arrive")
        deliver_local(target, frame)

    def deliver(self, body, observed=None):
        target = next((s for s in local_sessions() if s["pid"] == body["to_pid"]), None)
        if not target: return {"ok": False, "error": "target session not found"}
        from_path, from_name, px = self.reply_origin(body["origin"], observed)
        content = rewrite_from(body["content"], from_path, from_name)
        self.hand_over(target, px, make_frame(content, from_path, body.get("msg_id")))
        log(f"delivered to '{target['name']}' (pid {target['pid']}) from {from_name}")
        return {"ok": True, "delivered_to": target["name"]}

    def control(self, body, observed=None):
        """Pass the remote recipient's receipt (peer_message_status) on to the local sender; orig_msg_id is preserved across
        the relay, so Claude matches the receipt to the message it sent."""
        target = next((s for s in local_sessions() if s["pid"] == body["to_pid"]), None)
        if not target: return {"ok": False, "error": "target session not found"}
        f = sanitize_receipt(body.get("frame"))
        if f is None: return {"ok": False, "error": "unsupported control frame"}
        from_path, from_name, px = self.reply_origin(body["origin"], observed)
        self.hand_over(target, px, {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "control", **f, "from": f"uds:{from_path}"})
        log(f"receipt {f['status']} for {f.get('orig_msg_id', '?')[:8]} delivered to '{target['name']}' (pid {target['pid']}) from {from_name}")
        return {"ok": True, "delivered_to": target["name"]}

    def serve(self):
        relay = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _auth(self):
                if self.headers.get(SECRET_HEADER) != relay.a.secret:
                    self.send_response(401); self.end_headers(); return False
                relay.learn((self.headers.get(LABEL_HEADER) or "")[:64], self.client_address[0])
                return True
            def _json(self, code, obj):
                b = json.dumps(obj).encode(); self.send_response(code)
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
                self.end_headers(); self.wfile.write(b)
            def _from_loopback(self): return self.client_address[0] in ("127.0.0.1", "::1")
            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if path == "/health":
                    return self._json(200, {"ok": True, "label": relay.a.label, "version": __version__,
                                            "peers": relay.a.peer, "proxies": len(relay.proxies)})
                if not self._auth(): return
                if path == "/sessions":
                    return self._json(200, {"label": relay.a.label, "sessions": local_sessions()})
                if path == "/status":
                    return self._json(200, relay.status())
                self._json(404, {"error": "not found"})
            def do_POST(self):
                if not self._auth(): return
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/shutdown":
                    # Graceful stop without signals, on every platform (Windows has no SIGTERM). Local machine only.
                    if not self._from_loopback(): return self._json(403, {"error": "local only"})
                    self._json(200, {"ok": True})
                    return threading.Thread(target=srv.shutdown, daemon=True).start()
                if self.path in ("/deliver", "/control"):
                    try: return self._json(200, (relay.deliver if self.path == "/deliver" else relay.control)(body, self.client_address[0]))
                    except Exception as e: return self._json(500, {"ok": False, "error": str(e)})
                self._json(404, {"error": "not found"})

        srv = ThreadingHTTPServer((self.a.bind, self.a.port), H)
        log(f"relay '{self.a.label}' v{__version__} listening on {self.a.bind}:{self.a.port}, "
            f"advertise={self.a.advertise}{'' if self.pinned else ' (auto-monitored)'}, peers={self.a.peer}")
        threading.Thread(target=self.reconcile, daemon=True).start()
        threading.Thread(target=self.watchdog, daemon=True).start()
        def bye(*_): sys.exit(0)
        install_term_handlers(bye)
        try:
            srv.serve_forever()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            self.stop_all_proxies()
            srv.server_close()


# ---------------------------------------------------------------- one-shot CLI
def need_secret(a, cfg):
    return resolve(a, cfg, "secret", env="PEERLINK_SECRET") or sys.exit("secret required (--secret / config / PEERLINK_SECRET)")


def peer_list(a, cfg):
    return resolve(a, cfg, "peer", []) or cfg.get("peers", [])


def print_sessions(sessions, indent="  "):
    for s in sessions:
        print(f"{indent}{s['pid']:>6}  {s['status'] or '-':<6} {s['name']}")


def relay_status(port, secret):
    """The running relay's own monitoring state (Relay.status); None if an old version doesn't know /status or the secret is wrong."""
    try: return http_json("127.0.0.1", port, secret or "", "GET", "/status", timeout=2)
    except Exception: return None


def peer_line(p):
    if p["up"]: return f"{p['entry']}  UP  label={p['label']} addr={p['addr']} (for {fmt_dur(p['since'])})"
    if p["up"] is False: return f"{p['entry']}  DOWN for {fmt_dur(p['since'])}; the relay keeps retrying on its own: {p['error']}"
    return f"{p['entry']}  not tried yet"


def cmd_who(a, cfg):
    """Who is there? The local relay, local sessions, proxies and the sessions on peers."""
    port = resolve(a, cfg, "port", DEFAULT_PORT)
    secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET")
    if a.host:  # remote machine only
        h, prt = split_host(a.host, port)
        r = http_json(h, prt, secret or sys.exit("secret required"), "GET", "/sessions")
        print(f"{r.get('label')} ({h}:{prt}):"); print_sessions(r["sessions"]); return
    try:
        h = http_json("127.0.0.1", port, "", "GET", "/health", timeout=2)
        print(f"relay: UP  label={h['label']} v{h['version']} peers={h['peers']} proxies={h['proxies']}")
        st = relay_status(port, secret)
        if st:
            net = {True: "ok", False: "DOWN", None: "?"}[st["network"]]
            print(f"       addr={st['advertise']}{' (auto-monitored)' if st['advertise_auto'] else ''}  network={net}  "
                  f"wakes={st['wakes']}  restarts={st['restarts']}")
            for pr in st["peers"]: print(f"       {peer_line(pr)}")
    except Exception as e:
        print(f"relay: DOWN on 127.0.0.1:{port} ({e.__class__.__name__})  -> start it with 'peerlink up'")
    sess = local_sessions(include_proxies=True)
    real = [s for s in sess if not s["proxy"]]; prox = [s for s in sess if s["proxy"]]
    print(f"\nlocal ({len(real)}):"); print_sessions(real)
    print(f"\nremote via proxy ({len(prox)}):")
    for s in prox:
        print(f"  {s['pid']:>6}  {s['status'] or '-':<6} {s['name']}   <- {s['proxy']['host']}:{s['proxy']['port']} pid {s['proxy']['remotePid']}")
    peers = peer_list(a, cfg)
    if peers:
        print("\npeers:")
        for pth in peers:
            h, prt = split_host(pth, port)
            try:
                r = http_json(h, prt, secret or "", "GET", "/sessions", timeout=3)
                print(f"  {h}:{prt}  UP  label={r['label']}"); print_sessions(r["sessions"], indent="      ")
            except Exception as e:
                print(f"  {h}:{prt}  DOWN ({e})")


def resolve_target(a, cfg):
    """'label/name' or --host + name -> (host, port, relay_sessions, target)."""
    port = resolve(a, cfg, "port", DEFAULT_PORT); secret = need_secret(a, cfg)
    name = a.to
    if a.host:
        h, prt = split_host(a.host, port)
        r = http_json(h, prt, secret, "GET", "/sessions")
    elif "/" in a.to:
        label, name = a.to.split("/", 1)
        for pth in peer_list(a, cfg):
            h, prt = split_host(pth, port)
            try: r = http_json(h, prt, secret, "GET", "/sessions", timeout=3)
            except Exception: continue
            if r.get("label") == label: break
        else:
            sys.exit(f"no peer with label '{label}' found. Peers: {peer_list(a, cfg) or '(no config)'}")
    else:
        sys.exit("give the target as 'label/session name' or use --host")
    t = find_session(r["sessions"], name)
    if not t: sys.exit(f"no single match for '{name}'. Sessions: {[s['name'] for s in r['sessions']]}")
    return h, prt, secret, t


def cmd_send(a, cfg):
    """One-off send without a proxy (there is no reply route)."""
    h, prt, secret, t = resolve_target(a, cfg)
    label = resolve(a, cfg, "label", HOSTNAME)
    content = wrap_content(a.text, NOREPLY_PATH, f"{label}/cli")
    body = {"to_pid": t["pid"], "content": content,
            "origin": {"host": "", "port": 0, "pid": None, "name": "cli", "label": label}}
    r = http_json(h, prt, secret, "POST", "/deliver", body)
    print(f"-> {t['name']} @ {h}:{prt}: {'ok' if r.get('ok') else r}")


def cmd_doctor(a, cfg):
    """Check the environment; every line starts with ok/warn/FAIL and a next step is suggested at the end. Exit code: 1 if any FAIL."""
    fails, warns, hints = [], [], []
    def ok(m, _hint=None): print(f"  ok    {m}")
    def warn(m, hint=None): warns.append(m); print(f"  warn  {m}"); hint and hints.append(hint)
    def fail(m, hint=None): fails.append(m); print(f"  FAIL  {m}"); hint and hints.append(hint)

    print("peerlink doctor")
    v = sys.version_info
    (ok if v >= (3, 9) else fail)(f"python {v.major}.{v.minor}" + ("" if v >= (3, 9) else " (3.9+ required)"))
    try:
        claude = shutil.which("claude") or "claude"  # on Windows, which resolves claude.cmd/.exe
        cv = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=5).stdout.strip().split()[0]
        (ok if cv == CLAUDE_VERSION_TESTED else warn)(f"claude {cv}" + ("" if cv == CLAUDE_VERSION_TESTED else f" (tested: {CLAUDE_VERSION_TESTED}; if proxies don't show up in ListAgents the protocol may have changed)"))
    except Exception:
        if IS_WIN: ok("claude CLI is not on PATH (you may be using Claude Desktop; session records are in ~/.claude/sessions)")
        else: warn("claude CLI not found (not on PATH?)")
    if not shutil.which("peerlink"):
        bindir = os.path.expanduser("~/.local/bin")
        warn("'peerlink' is not on PATH",
             f"python -m peerlink ... or re-run install.ps1 (it adds {bindir} to PATH)" if IS_WIN else
             f"export PATH=\"{bindir}:$PATH\"  (or use python3 -m peerlink / python3 ~/.peerlink/peerlink/relay.py)")
    else:
        ok("peerlink is on PATH")
    sst = skill_state()
    if sst in ("linked", "current"): ok("Claude Code skill is installed")
    elif sst in ("missing", "outdated") and os.path.isdir(os.path.dirname(os.path.dirname(SKILL_DST))):
        warn("the Claude Code skill is " + ("not installed" if sst == "missing" else "out of date"), "peerlink skill")

    port = resolve(a, cfg, "port", DEFAULT_PORT)
    secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET")
    peers = peer_list(a, cfg)
    label = resolve(a, cfg, "label", HOSTNAME)
    if not os.path.exists(CONFIG_PATH):
        fail(f"no config: {CONFIG_PATH}", "peerlink setup   (the user runs it themselves; the pairing code must not be typed into the chat)")
    else:
        ok(f"config: {CONFIG_PATH}")
        if not secret: fail("no pairing code in the config", "peerlink setup")
        elif secret.startswith(("CHANGE", "DEGISTIR")): fail("the pairing code in the config is a placeholder", "peerlink setup")  # DEGISTIR: placeholder of older example configs
        if not peers: fail("no other computer added yet", "peerlink peer add <address of the other computer>   (or: peerlink setup)")
        if label == HOSTNAME and not cfg.get("label"): warn(f"no label set, the hostname will be used: {HOSTNAME}")

    if IS_WIN:
        (ok if os.path.isdir(SESS_DIR) else warn)(f"session records: {SESS_DIR}" + ("" if os.path.isdir(SESS_DIR) else " does not exist: no Claude Code session has run on this machine"))
    elif os.path.isdir(SOCK_DIR):
        st = os.stat(SOCK_DIR)
        (ok if st.st_uid == os.getuid() and (st.st_mode & 0o077) == 0 else fail)(f"{SOCK_DIR} (uid={st.st_uid}, mode={oct(st.st_mode & 0o777)})")
    else:
        warn(f"{SOCK_DIR} does not exist: no Claude Code session has run on this machine")
    sess = local_sessions(include_proxies=True)
    real = [s for s in sess if not s["proxy"]]; prox = [s for s in sess if s["proxy"]]
    (ok if real else warn)(f"local sessions: {len(real)}" + ("" if real else " (the remote side can't write to you, you can write to it)"))
    stale = 0
    for p in glob.glob(f"{SESS_DIR}/*.json"):
        try: r = read_json(p)
        except Exception: continue
        if r.get(PROXY_MARK) and not pid_alive(int(r.get("pid", 0))): stale += 1
    (warn if stale else ok)(f"stale proxy records: {stale}", "peerlink clean" if stale else None)

    relay_up = False
    try:
        h = http_json("127.0.0.1", port, "", "GET", "/health", timeout=2); relay_up = True
        ok(f"relay UP: label={h['label']} v{h['version']} proxies={h['proxies']}")
        if h["label"] != label: warn(f"the running relay's label ({h['label']}) differs from the config ({label}); it was started with an old config")
    except Exception as e:
        fail(f"relay DOWN (127.0.0.1:{port}: {e.__class__.__name__})", "peerlink up -d")
    st = relay_status(port, secret) if relay_up else None
    if st:  # the relay monitors itself; just show what it sees here (warnings may be transient and fix themselves)
        net_ok = st["network"] is not False
        (ok if net_ok else warn)(f"local address the relay sees: {st['advertise']}" + (" (auto-monitored)" if st["advertise_auto"] else " (pinned in the config)")
                                 + ("" if net_ok else "; no network, it will carry on by itself when it returns"))
        (ok if st["tick_age"] < 60 else warn)(f"relay monitor loop is alive (last round {st['tick_age']:.0f} s ago)")
        for pr in st["peers"]: (ok if pr["up"] else warn)(f"relay's view of the peer: {peer_line(pr)}")
    ok(f"proxy sessions: {len(prox)}") if prox else (warn("no proxies: peers are unreachable or have no sessions") if relay_up else None)
    if SERVICE:
        if autostart_enabled():
            if SERVICE.supervised and not supervised_active():
                warn(f"autostart is on ({SERVICE.kind}), but the service is not loaded", "peerlink up -d")
            else:
                ok(f"autostart is on ({SERVICE.kind})")
        else:
            warn("autostart is off: the relay won't start after a reboot", "peerlink autostart on")
    if IS_WIN:
        rule = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=peerlink"], capture_output=True).returncode == 0
        if rule: ok("firewall: inbound rule 'peerlink' exists")
        else: warn(f"firewall: no 'peerlink' rule; other machines may not be able to reach TCP {port}",
                   f"administrator PowerShell: New-NetFirewallRule -DisplayName peerlink -Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private")

    for pth in peers:
        h, prt = split_host(pth, port)
        try:
            r = http_json(h, prt, secret or "", "GET", "/sessions", timeout=3)
            if r.get("label") == label: fail(f"peer {h}:{prt} has the same label as you ({label}); labels must be unique per machine", "--label with a different name")
            else: ok(f"peer {h}:{prt} UP label={r['label']} sessions={len(r['sessions'])}")
        except RuntimeError as e:
            if "401" in str(e): fail(f"peer {h}:{prt} 401: pairing code mismatch", "both machines must use the same pairing code (peerlink secret)")
            else: fail(f"peer {h}:{prt} error: {e}")
        except socket.timeout:
            fail(f"peer {h}:{prt} timed out: wrong IP, machine is off, or a firewall is blocking port {prt}", "on the other machine: peerlink doctor; on macOS, allow incoming connections for python3 in the firewall")
        except ConnectionRefusedError:
            fail(f"peer {h}:{prt} connection refused: the machine is up but the relay is not running", "on the other machine: peerlink up")
        except OSError as e:
            if e.errno in (65, 51, 113, 101, 10065, 10051):  # EHOSTUNREACH / ENETUNREACH (macOS, Linux, Windows WSA)
                fail(f"peer {h}:{prt} not on the network (no route to host): wrong IP, or the machine is not on this network",
                     "on the other machine, check the IP: ipconfig getifaddr en0 (macOS) / hostname -I (Linux) / ipconfig (Windows); then fix peers in the config")
            else:
                fail(f"peer {h}:{prt} {e.__class__.__name__}: {e}")
        except Exception as e:
            fail(f"peer {h}:{prt} {e.__class__.__name__}: {e}")

    print()
    if hints:
        print("next step:"); [print(f"  - {x}") for x in dict.fromkeys(hints)]
    print(f"{'PROBLEMS FOUND' if fails else 'READY'}: {len(fails)} failure(s), {len(warns)} warning(s)")
    sys.exit(1 if fails else 0)


# ---------------------------------------------------------------- config commands
def save_config(cfg, path=None):
    path = path or CONFIG_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f: json.dump(cfg, f, indent=2, ensure_ascii=False); f.write("\n")
    private_file(path)


def restart_if_running(a, cfg, why):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if relay_health(port) or supervised_active():
        print(f"restarting the relay ({why})...")
        cmd_restart(a, cfg)
    else:
        print("relay is not running; to start it: peerlink up -d")


def cmd_peer(a, cfg):
    peers = list(cfg.get("peers", []))
    if a.action == "ls":
        if not peers: print("no peers. add one: peerlink peer add <host>[:port]"); return
        port = resolve(a, cfg, "port", DEFAULT_PORT); secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET") or ""
        for pth in peers:
            h, prt = split_host(pth, port)
            try:
                r = http_json(h, prt, secret, "GET", "/sessions", timeout=3)
                print(f"  {pth:<32} UP    label={r['label']}  sessions={len(r['sessions'])}")
            except RuntimeError as e:
                print(f"  {pth:<32} 401   pairing code mismatch" if "401" in str(e) else f"  {pth:<32} ERROR {e}")
            except Exception as e:
                print(f"  {pth:<32} DOWN  {e.__class__.__name__}")
        return
    if not a.hosts: sys.exit("give at least one host: peerlink peer add <host>[:port]")
    if a.action == "add":
        new = [h for h in a.hosts if h not in peers]
        if not new: print("already in the list:", ", ".join(a.hosts)); return
        cfg["peers"] = peers + new; save_config(cfg, a.config)
        print("added:", ", ".join(new), "| peers =", cfg["peers"])
    elif a.action == "rm":
        gone = [h for h in a.hosts if h in peers]
        if not gone: sys.exit(f"not in the list: {', '.join(a.hosts)} | peers = {peers}")
        cfg["peers"] = [h for h in peers if h not in gone]; save_config(cfg, a.config)
        print("removed:", ", ".join(gone), "| peers =", cfg["peers"])
    restart_if_running(a, cfg, "peer list changed")


def cmd_label(a, cfg):
    if not a.name:
        print(f"label: {cfg.get('label') or HOSTNAME + ' (default: hostname)'}"); return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", a.name):
        sys.exit("label: must start with a letter or digit, at most 32 characters, only letters, digits and . _ -")
    cfg["label"] = a.name; save_config(cfg, a.config)
    print(f"label = {a.name}  (on remote machines your sessions appear as '{a.name}/<name>')")
    restart_if_running(a, cfg, "label changed")


CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes (i, l, o, 0, 1)


def new_pairing_code():
    """A short code people can read out and type: four groups of five characters (about 99 bits). It is the shared secret."""
    return "-".join("".join(secrets.choice(CODE_ALPHABET) for _ in range(5)) for _ in range(4))


def clean_code(s):
    """A pairing code that was typed or pasted: ignore case, spaces and missing dashes. Anything that doesn't look like one of
    our codes (an older long secret, a self-chosen passphrase) is returned unchanged."""
    s = s.strip()
    flat = re.sub(r"[ -]", "", s).lower()
    if re.fullmatch(r"[A-Za-z0-9]{5}([ -]?[A-Za-z0-9]{5}){3}", s) and set(flat) <= set(CODE_ALPHABET):
        return "-".join(flat[i:i + 5] for i in range(0, 20, 5))
    return s


def cmd_secret(a, cfg):
    import getpass
    if a.generate:
        val = new_pairing_code(); print(val); print("(use this same pairing code on the other computers)", file=sys.stderr)
    elif not sys.stdin.isatty():
        val = clean_code(sys.stdin.readline())
    else:
        val = clean_code(getpass.getpass("pairing code (input is hidden): "))
    if len(val) < 16: sys.exit("the pairing code must be at least 16 characters (suggestion: peerlink secret --generate)")
    cfg["secret"] = val; save_config(cfg, a.config)
    print(f"pairing code saved ({len(val)} characters) -> {a.config or CONFIG_PATH}")
    restart_if_running(a, cfg, "pairing code changed")


def _ask(prompt, default=""):
    s = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return s or default


def _yes(prompt, default=True):
    s = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not s else s in ("y", "yes")


def cmd_setup(a, cfg):
    try:
        _setup(a, cfg)
    except (EOFError, KeyboardInterrupt):
        sys.exit("\ncancelled (no input available). Run it in a terminal: peerlink setup")


def print_next_steps(label, ip, code, peers):
    """What to do next, with this computer's details filled in so it can be copied. `code` is the pairing code if it was
    generated just now (it is shown only then), else None. The first computer (no code yet known elsewhere, or no peer
    address) gets the full instructions for the other computer; a computer paired with a code it was given only needs the
    last step on the first one."""
    print(f"\nThis computer: {label}" + (f" ({ip})" if ip else ""))
    if peers and not code:
        print(f"Last step, on the other computer: peerlink peer add {ip or '<the address of this computer>'}")
        print("(skip it if you already entered this computer's address there)")
        return
    print("On your other computer:")
    print("  1. install peerlink: https://github.com/mehmetraufoguz/peerlink#install")
    print("  2. run: peerlink setup")
    print(f"  3. answer: name = anything but '{label}'; pairing code = " + (code or "the same one you used here")
          + f"; address = {ip or 'the IP address of this computer'}")
    if not peers:
        print("Then, back here: peerlink peer add <address of the other computer>")


def _setup(a, cfg):
    """Interactive pairing: asks for a name, the pairing code and the address of the other computer, writes the config,
    starts the relay (optionally with autostart at login) and runs doctor. Flags (--label/--secret/--peer) skip the
    questions; the install scripts (install.sh / install.ps1) don't run this command, the user runs it separately."""
    import getpass
    interactive = sys.stdin is not None and sys.stdin.isatty()
    print("peerlink setup: connect this computer to your other computer(s)   (config: %s)\n" % (a.config or CONFIG_PATH))

    # 1) name
    label = a.label
    if not label:
        default = cfg.get("label") or HOSTNAME
        if interactive:
            print("1/3  Name of this computer. Your Claude sessions show up as 'name/session' on the others.")
            label = _ask("     name (press Enter for the suggestion)", default)
        else:
            label = default
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", label):
        sys.exit("name: must start with a letter or digit, at most 32 characters, only letters, digits and . _ -")

    # 2) pairing code (the shared secret)
    have = cfg.get("secret") if cfg.get("secret") and not str(cfg["secret"]).startswith(("CHANGE", "DEGISTIR")) else None
    generated = None
    if a.secret:
        secret = a.secret
    elif have and (not interactive or _yes("2/3  Keep the saved pairing code?", True)):
        secret = have; print("     kept the existing pairing code")
    elif interactive:
        print("2/3  Pairing code: one short code, the same on every computer.")
        print("     First computer: just press Enter and a new code is made for you.")
        print("     Other computers: paste the code from the first one (typing is hidden).")
        secret = clean_code(getpass.getpass("     code: "))
        if not secret:
            secret = generated = new_pairing_code()
            print(f"     new pairing code: {secret}")
            print("     keep it handy: you enter it on your other computer")
    else:
        sys.exit("no pairing code: run in a terminal or pass --secret")
    if len(secret) < 16: sys.exit("the pairing code must be at least 16 characters")

    # 3) the other computer(s)
    peers = list(a.peer)
    if not peers:
        current = list(cfg.get("peers", []))
        if interactive:
            print("3/3  Address of your other computer: its IP address (like 192.168.1.20) or name (like macb.local).")
            print("     Find it there: macOS 'ipconfig getifaddr en0' - Linux 'hostname -I' - Windows 'ipconfig'")
            print("     Don't have it yet? Press Enter to skip and add it later with: peerlink peer add <address>")
            raw = _ask("     address", ", ".join(current))
            peers = [x for x in re.split(r"[,\s;]+", raw) if x]
        else:
            peers = current

    cfg = {**cfg, "label": label, "secret": secret, "peers": peers}
    cfg.setdefault("port", DEFAULT_PORT); cfg.setdefault("bind", "0.0.0.0"); cfg.setdefault("advertise", None); cfg.setdefault("interval", 5)
    save_config(cfg, a.config)
    print(f"\nsaved: name={label}, other computers={peers or '(none yet)'}, pairing code=({len(secret)} characters)")
    if a.no_start: return

    # 4) start
    print("\nstarting the relay...")
    a.daemon = True; cmd_restart(a, cfg)
    if SERVICE and not autostart_enabled() and (a.autostart or (interactive and _yes("\nStart automatically at login?", True))):
        a.action = "on"; cmd_autostart(a, cfg)
    if interactive and skill_state() in ("missing", "outdated") and os.path.isdir(os.path.dirname(os.path.dirname(SKILL_DST))) \
            and _yes("\nInstall the peerlink skill, so Claude can help you use peerlink?", True):
        a.action = "install"; cmd_skill(a, cfg)
    print_next_steps(label, cfg.get("advertise") or detect_local_ip(), generated, peers)
    if peers:
        print()
        cmd_doctor(a, cfg)


# ---------------------------------------------------------------- the Claude Code skill
SKILL_SRC = os.path.join(REPO_DIR, "skills", "peerlink")
SKILL_DST = os.path.expanduser("~/.claude/skills/peerlink")


def _read_bytes(path):
    try:
        with open(path, "rb") as f: return f.read()
    except OSError: return None


def skill_state():
    """missing | linked (a link into a checkout, kept current by git) | current | outdated (our own older copy) |
    foreign (something else lives there) | unavailable (this install ships no skill files)"""
    mine = _read_bytes(os.path.join(SKILL_SRC, "SKILL.md"))
    if mine is None: return "unavailable"
    if not os.path.lexists(SKILL_DST): return "missing"
    theirs = _read_bytes(os.path.join(SKILL_DST, "SKILL.md"))
    if theirs is None or b"name: peerlink" not in theirs: return "foreign"
    if os.path.islink(SKILL_DST) or os.path.realpath(SKILL_DST) == os.path.realpath(SKILL_SRC): return "linked"
    return "current" if theirs == mine else "outdated"


def cmd_skill(a, cfg):
    st = skill_state()
    if st == "unavailable": sys.exit("this install doesn't include the skill files; use: npx skills add mehmetraufoguz/peerlink -g")
    if getattr(a, "action", "install") == "status":
        print(f"skill: {st} ({SKILL_DST})"); return
    if st in ("linked", "current"):
        print(f"skill already installed: {SKILL_DST}"); return
    if st == "foreign": sys.exit(f"{SKILL_DST} exists and is not the peerlink skill; move it away first")
    try:
        if st == "outdated": shutil.rmtree(SKILL_DST)
        os.makedirs(os.path.dirname(SKILL_DST), exist_ok=True)
        shutil.copytree(SKILL_SRC, SKILL_DST, ignore=shutil.ignore_patterns("__pycache__"))
    except OSError as e:
        sys.exit(f"could not install the skill into {SKILL_DST}: {e}")
    print(f"skill installed: {SKILL_DST}" + ("  (refreshed; run this again after updating peerlink)" if st == "outdated" else ""))


def cmd_config(a, cfg):
    shown = dict(cfg)
    if shown.get("secret"): shown["secret"] = shown["secret"][:4] + "…" + f"({len(shown['secret'])})"
    print(f"{a.config or CONFIG_PATH}"); print(json.dumps(shown, indent=2, ensure_ascii=False))


def cmd_clean(a, cfg):
    n = 0
    for p in glob.glob(f"{SESS_DIR}/*.json"):
        try: r = read_json(p)
        except Exception: continue
        if r.get(PROXY_MARK) and not pid_alive(int(r.get("pid", 0))): n += remove_session_files(int(r["pid"]))
    print(f"removed {n} stale proxy file(s)")


def relay_health(port, timeout=1.5):
    try: return http_json("127.0.0.1", port, "", "GET", "/health", timeout=timeout)
    except Exception: return None


def read_pid():
    try: return int(open(PID_PATH).read().strip())
    except Exception: return None


# ---------------------------------------------------------------- service: start automatically at login
# Interface (SERVICE in the platform layer): kind, supervised (does it watch the process and restart it after a crash),
# installed(), active() (loaded in the supervisor), install(), start(port), stop(), remove(), describe().
def tail_log(n=5):
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f: return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def wait_health(port, want=True, tries=40):
    for _ in range(tries):
        if bool(relay_health(port, 0.5)) == want: return True
        time.sleep(0.25)
    return False


TCC_DIRS = ("Documents", "Desktop", "Downloads")
RUNTIME_DIR = os.path.expanduser("~/.peerlink")


def runtime_relay_path():
    """Path of relay.py for the service. If the repo is in a macOS privacy-protected folder (Documents/Desktop/Downloads)
    launchd can't read it there; create a working copy under ~/.peerlink and use that."""
    rel = os.path.relpath(REPO_DIR, os.path.expanduser("~"))
    if not IS_MAC or rel.split(os.sep)[0] not in TCC_DIRS:
        return os.path.abspath(__file__)
    if not os.path.isdir(os.path.join(RUNTIME_DIR, ".git")):
        log(f"repo is in a privacy-protected folder ({rel}); cloning it to {RUNTIME_DIR} for launchd")
        r = subprocess.run(["git", "clone", "-q", REPO_DIR, RUNTIME_DIR], capture_output=True, text=True)
        if r.returncode != 0: sys.exit(f"clone failed: {r.stderr.strip()}")
    else:
        subprocess.run(["git", "-C", RUNTIME_DIR, "pull", "-q", "--ff-only"], capture_output=True)
    return os.path.join(RUNTIME_DIR, "peerlink", "relay.py")


class Launchd:
    """macOS: a plist in ~/Library/LaunchAgents; KeepAlive restarts it if it crashes."""
    kind, supervised = "launchd", True

    @staticmethod
    def _domain(): return f"gui/{os.getuid()}"

    def describe(self): return PLIST_PATH
    def installed(self): return os.path.exists(PLIST_PATH)

    def active(self):
        return subprocess.run(["launchctl", "print", f"{self._domain()}/{LAUNCHD_LABEL}"], capture_output=True).returncode == 0

    def install(self):
        plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>{runtime_relay_path()}</string>
    <string>up</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>WorkingDirectory</key><string>{os.path.expanduser("~")}</string>
  <key>StandardOutPath</key><string>{LOG_PATH}</string>
  <key>StandardErrorPath</key><string>{LOG_PATH}</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
</dict>
</plist>
"""
        os.makedirs(os.path.dirname(PLIST_PATH), exist_ok=True)
        with open(PLIST_PATH, "w", encoding="utf-8") as f: f.write(plist)

    def start(self, port):
        """Load the plist (kickstart if already loaded); if the relay doesn't become healthy, unload the service (no KeepAlive loop)."""
        if not self.active():
            r = subprocess.run(["launchctl", "bootstrap", self._domain(), PLIST_PATH], capture_output=True, text=True)
            if r.returncode != 0: sys.exit(f"launchctl bootstrap failed: {r.stderr.strip()}")
        else:
            subprocess.run(["launchctl", "kickstart", "-k", f"{self._domain()}/{LAUNCHD_LABEL}"], capture_output=True)
        if not wait_health(port):
            self.stop()
            sys.exit(f"relay did not start under launchd; the service was unloaded. log ({LOG_PATH}):\n{tail_log()}")

    def stop(self):
        if self.active():
            subprocess.run(["launchctl", "bootout", f"{self._domain()}/{LAUNCHD_LABEL}"], capture_output=True)

    def remove(self):
        self.stop()
        try: os.unlink(PLIST_PATH); return True
        except FileNotFoundError: return False


UNIT_NAME = "peerlink.service"
UNIT_PATH = os.path.expanduser(f"~/.config/systemd/user/{UNIT_NAME}")


class Systemd:
    """Linux: systemd user service (Restart=always). To start without a login session: loginctl enable-linger."""
    kind, supervised = "systemd --user", True

    @staticmethod
    def _ctl(*args): return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)

    def describe(self): return UNIT_PATH
    def installed(self): return os.path.exists(UNIT_PATH)
    def active(self): return self._ctl("is-active", "--quiet", UNIT_NAME).returncode == 0

    def install(self):
        unit = f"""[Unit]
Description=peerlink relay (LAN messaging between Claude Code sessions)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={sys.executable} {runtime_relay_path()} up
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
StandardOutput=append:{LOG_PATH}
StandardError=append:{LOG_PATH}

[Install]
WantedBy=default.target
"""
        os.makedirs(os.path.dirname(UNIT_PATH), exist_ok=True)
        with open(UNIT_PATH, "w", encoding="utf-8") as f: f.write(unit)
        self._ctl("daemon-reload")
        r = self._ctl("enable", UNIT_NAME)
        if r.returncode != 0: sys.exit(f"systemctl enable failed: {r.stderr.strip()}")

    def start(self, port):
        r = self._ctl("restart", UNIT_NAME)
        if r.returncode != 0: sys.exit(f"systemctl restart failed: {r.stderr.strip()}")
        if not wait_health(port):
            self.stop()
            sys.exit(f"relay did not start under systemd; the service was stopped. log ({LOG_PATH}):\n{tail_log()}")

    def stop(self): self._ctl("stop", UNIT_NAME)

    def remove(self):
        self._ctl("disable", "--now", UNIT_NAME)
        try: os.unlink(UNIT_PATH); removed = True
        except FileNotFoundError: removed = False
        self._ctl("daemon-reload")
        return removed


class WindowsStartup:
    """Windows: a hidden-running .vbs in the Startup folder. Needs no admin rights (schtasks /SC ONLOGON would).
    Doesn't supervise the process: if it crashes it is not restarted, it starts again at the next login."""
    kind, supervised = "Startup folder", False

    @staticmethod
    def _path():
        appdata = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
        return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "peerlink.vbs")

    @staticmethod
    def _pythonw():
        d, name = os.path.split(sys.executable)
        w = os.path.join(d, "pythonw.exe")  # opens no console window; output is redirected to the log file in main()
        return w if name.lower() in ("python.exe", "pythonw.exe") and os.path.exists(w) else sys.executable

    def describe(self): return self._path()
    def installed(self): return os.path.exists(self._path())
    def active(self): return False

    def install(self):
        q = lambda s: '""' + s + '""'  # double quote inside a VBScript string
        vbs = ('CreateObject("WScript.Shell").Run "' + q(self._pythonw()) + " " + q(runtime_relay_path()) + ' up", 0, False\r\n')
        os.makedirs(os.path.dirname(self._path()), exist_ok=True)
        with open(self._path(), "w", encoding="mbcs", newline="") as f: f.write(vbs)  # WScript reads it using the ANSI code page

    def start(self, port):
        logf = open(LOG_PATH, "ab")
        subprocess.Popen([self._pythonw(), runtime_relay_path(), "up"], stdout=logf, stderr=subprocess.STDOUT,
                         env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **detached_popen_kwargs())
        if not wait_health(port): sys.exit(f"relay did not start; log ({LOG_PATH}):\n{tail_log()}")

    def stop(self): pass  # no supervisor; stop_foreground_relay stops the relay

    def remove(self):
        try: os.unlink(self._path()); return True
        except FileNotFoundError: return False


def _pick_service():
    # tests under a temporary HOME must not touch the user's real launchd/systemd job: its label is global, not per-HOME
    if os.environ.get("PEERLINK_NO_SERVICE"): return None
    if IS_MAC: return Launchd()
    if IS_WIN: return WindowsStartup()
    if sys.platform.startswith("linux") and shutil.which("systemctl"): return Systemd()
    return None


SERVICE = _pick_service()


def autostart_enabled(): return bool(SERVICE and SERVICE.installed())
def supervised_active(): return bool(SERVICE and SERVICE.supervised and SERVICE.active())
def supervised_enabled(): return bool(SERVICE and SERVICE.supervised and SERVICE.installed())


def stop_foreground_relay(port, secret=None):
    """Stop a relay started with up / up -d. First the graceful route (local POST /shutdown; no signals, works on Windows too),
    then the pidfile, then a process scan. Doesn't touch the service supervisor. Returns (pid | True | None, stopped?)."""
    pid = read_pid(); was_up = bool(relay_health(port)); stopped = not was_up
    if was_up and secret:
        try: http_json("127.0.0.1", port, secret, "POST", "/shutdown", {}, timeout=3)
        except Exception: pass
        stopped = wait_health(port, want=False, tries=20)
    if not stopped:
        pids = [pid] if pid and pid_alive(pid) else find_relay_pids()
        for p in pids: kill_pid(p)
        pid = pid or (pids[0] if pids else None)
        stopped = wait_health(port, want=False)
    try: os.unlink(PID_PATH)
    except FileNotFoundError: pass
    return (pid or (True if was_up else None)), stopped


def _secret_for_stop(a, cfg): return resolve(a, cfg, "secret", env="PEERLINK_SECRET")


def cmd_autostart(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if not SERVICE:
        if a.action == "status": print(f"autostart: not supported on this platform ({sys.platform})"); return
        sys.exit(f"autostart is not supported on this platform ({sys.platform}: only launchd, systemd --user and the Windows Startup folder are supported)")
    if a.action == "status":
        print(f"autostart: {'on' if autostart_enabled() else 'off'}  ({SERVICE.kind}: {SERVICE.describe()})")
        if SERVICE.supervised: print(f"service:   {'loaded' if SERVICE.active() else 'not loaded'}   relay: {'UP' if relay_health(port) else 'DOWN'}")
        else: print(f"relay:     {'UP' if relay_health(port) else 'DOWN'}")
        return
    if a.action == "on":
        need_secret(a, cfg)
        if SERVICE.supervised:
            # if a relay started with up -d is running, let the service take it over
            if relay_health(port) and not SERVICE.active():
                _, stopped = stop_foreground_relay(port, _secret_for_stop(a, cfg))
                if not stopped: sys.exit(f"could not stop the existing relay on port {port}; try 'peerlink down'")
            SERVICE.install(); SERVICE.start(port)
            where = runtime_relay_path()
            note = f" (working copy: {RUNTIME_DIR})" if where.startswith(RUNTIME_DIR) and not REPO_DIR.startswith(RUNTIME_DIR) else ""
            print(f"autostart is on ({SERVICE.kind}): starts at login and is restarted if it crashes. relay UP (port {port}){note}")
        else:
            SERVICE.install()
            if not relay_health(port): SERVICE.start(port)
            print(f"autostart is on ({SERVICE.kind}): starts at login (not restarted automatically if it crashes). relay UP (port {port})")
    elif a.action == "off":
        removed = SERVICE.remove()
        if SERVICE.supervised:
            wait_health(port, want=False)
            print("autostart is off; relay stopped" + ("" if removed else " (there was no entry)") + ". To start it by hand: peerlink up -d")
        else:
            print("autostart is off" + ("" if removed else " (there was no entry)") + "; the running relay was left alone (to stop it: peerlink down)")


def package_manager():
    """'homebrew' or 'scoop' if this copy of peerlink was installed by that package manager (it owns the files, so updates go
    through it), else None."""
    real = os.path.realpath(REPO_DIR).lower().replace("\\", "/")
    if "/cellar/peerlink/" in real: return "homebrew"
    if "/scoop/apps/peerlink/" in real: return "scoop"
    return None


def cmd_update(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    pm = package_manager()
    if pm:
        upgrade = {"homebrew": "brew upgrade peerlink", "scoop": "scoop update peerlink"}[pm]
        print(f"peerlink was installed with {pm.capitalize()}, so it is updated there:\n  {upgrade}\n"
              "afterwards, apply the new version and refresh the Claude Code skill:\n  peerlink restart\n  peerlink skill")
        return
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        sys.exit(f"{REPO_DIR} is not a git repository (installed with pipx?). To update: pipx install --force git+https://github.com/mehmetraufoguz/peerlink")
    before = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["git", "-C", REPO_DIR, "pull", "--ff-only", "-q"], capture_output=True, text=True)
    if r.returncode != 0: sys.exit(f"git pull failed: {r.stderr.strip()}")
    after = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(f"repo: {before} -> {after}" + ("  (already up to date)" if before == after else ""), flush=True)
    # the installer is idempotent: CLI/skill/PATH get repaired; the relay is restarted if it is running
    skip_start = not (relay_health(port) or autostart_enabled())
    if IS_WIN:
        installer = os.path.join(REPO_DIR, "install.ps1")
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", installer]
        args += ["-NoStart"] if skip_start else []
    else:
        installer = os.path.join(REPO_DIR, "install.sh")
        args = ["bash", installer] + (["--no-start"] if skip_start else [])
    if os.path.exists(installer): subprocess.run(args)
    else: print(f"{os.path.basename(installer)} not found; only the repo was updated")


def cmd_up(a, cfg):
    a.secret = need_secret(a, cfg)
    a.peer = peer_list(a, cfg)
    a.port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    a.bind = resolve(a, cfg, "bind", "0.0.0.0")
    a.label = resolve(a, cfg, "label", HOSTNAME)
    a.interval = float(resolve(a, cfg, "interval", 5))
    explicit_advertise = resolve(a, cfg, "advertise")
    # Unless given by hand, the relay tracks the local IP while running (Wi-Fi change, late network); 127.0.0.1 is only the starting value when there is no network at all.
    a.advertise = explicit_advertise or detect_local_ip() or "127.0.0.1"
    a.advertise_pinned = bool(explicit_advertise)
    a.state_path = os.path.join(os.path.dirname(os.path.abspath(a.config or CONFIG_PATH)), "state.json")
    h = relay_health(a.port)
    if h:
        via = SERVICE.kind if supervised_active() else f"pid {read_pid() or '?'}"
        print(f"relay is already running: label={h['label']} v{h['version']} port={a.port} ({via}); to restart it: peerlink restart")
        sys.exit(0)
    if supervised_enabled() and getattr(a, "daemon", False):
        SERVICE.start(a.port)
        print(f"relay started under {SERVICE.kind}: label={a.label} port={a.port} log={LOG_PATH}"); return
    if getattr(a, "daemon", False):
        # Build the child's arguments from the resolved values (don't copy sys.argv: restart would loop back to itself).
        # The secret is not put on the command line (so it doesn't show in ps); it goes in an environment variable.
        argv = (["--config", a.config] if a.config else []) + ["up", "--port", str(a.port), "--bind", a.bind,
                "--label", a.label, "--interval", str(a.interval)]
        if explicit_advertise: argv += ["--advertise", explicit_advertise]  # don't pass the detected one: the child tracks it itself
        for pr in a.peer: argv += ["--peer", pr]
        os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
        logf = open(LOG_PATH, "ab")
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + argv, stdout=logf, stderr=subprocess.STDOUT,
                             env={**os.environ, "PEERLINK_SECRET": a.secret, "PYTHONIOENCODING": "utf-8"}, **detached_popen_kwargs())
        for _ in range(30):
            time.sleep(0.2)
            if relay_health(a.port): break
        else:
            print(f"relay did not start; log: {LOG_PATH}"); sys.exit(1)
        print(f"relay in the background: label={a.label} port={a.port} pid={p.pid} log={LOG_PATH}")
        return
    if not a.peer: log("warning: no peers (--peer) given; the relay accepts incoming messages but creates no proxies")
    os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
    with open(PID_PATH, "w") as f: f.write(str(os.getpid()))
    try:
        Relay(a).serve()
    finally:
        try: os.unlink(PID_PATH)
        except FileNotFoundError: pass


def cmd_down(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if supervised_active():
        SERVICE.stop(); wait_health(port, want=False)
        try: os.unlink(PID_PATH)
        except FileNotFoundError: pass
        cmd_clean(a, cfg)
        print(f"relay stopped (unloaded from the {SERVICE.kind} service; autostart is still on, it will start at the next login or with 'peerlink up -d')")
        return
    pid, stopped = stop_foreground_relay(port, _secret_for_stop(a, cfg))
    if not stopped:
        print("relay is still responding; end the process by hand (Windows: python / pythonw in Task Manager; others: pkill -f 'relay.py up')"); sys.exit(1)
    cmd_clean(a, cfg)
    print("relay stopped" if pid else "relay was not running")


def cmd_restart(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if supervised_enabled():
        if relay_health(port) and not SERVICE.active(): stop_foreground_relay(port, _secret_for_stop(a, cfg))  # an old up -d process
        SERVICE.start(port)
        cmd_clean(a, cfg)
        print(f"relay restarted under {SERVICE.kind} (port {port})"); return
    cmd_down(a, cfg)
    a.daemon = True
    cmd_up(a, cfg)


def setup_stdio():
    """Windows: under pythonw/the Startup folder there is no console (sys.stdout is None) -> redirect to the log file.
    So that the console code page (cp1254/cp437) doesn't choke on non-ASCII text such as accented letters -> UTF-8."""
    if sys.stdout is None or sys.stderr is None:
        logf = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
        if sys.stdout is None: sys.stdout = logf
        if sys.stderr is None: sys.stderr = logf
    for st in (sys.stdout, sys.stderr):
        try: st.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError): pass


def main(argv=None):
    setup_stdio()
    ap = argparse.ArgumentParser(prog="peerlink", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help=f"configuration file (default {CONFIG_PATH})")
    ap.add_argument("--version", action="version", version=f"peerlink {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--secret"); sp.add_argument("--port", type=int); sp.add_argument("--peer", action="append", default=[])
        return sp

    up = common(sub.add_parser("up", help="start the relay; remote sessions show up in ListAgents"))
    up.add_argument("--bind"); up.add_argument("--advertise", help="this machine's LAN IP"); up.add_argument("--label"); up.add_argument("--interval", type=float)
    up.add_argument("-d", "--daemon", action="store_true", help=f"run in the background (log: {LOG_PATH})")
    common(sub.add_parser("down", help="stop the background relay and clean up proxy records"))
    rs = common(sub.add_parser("restart", help="down + up -d (after a config change)"))
    rs.add_argument("--bind"); rs.add_argument("--advertise"); rs.add_argument("--label"); rs.add_argument("--interval", type=float)

    who = common(sub.add_parser("who", help="who is there: relay status, local sessions, proxies, peers"))
    who.add_argument("--host", help="list only the sessions of this remote machine")

    send = common(sub.add_parser("send", help="one-off message: peerlink send macB/\"Session name\" \"text\""))
    send.add_argument("--host", help="address of the remote relay directly, instead of a label"); send.add_argument("--label")
    send.add_argument("to", help="'label/session name' (or just the name with --host)"); send.add_argument("text")

    pe = sub.add_parser("peer", help="manage peer machines: add <host>... | rm <host>... | ls"); common(pe)
    pe.add_argument("action", choices=["add", "rm", "ls"]); pe.add_argument("hosts", nargs="*", help="HOST[:PORT] or a Bonjour name (Name.local)")
    lb = sub.add_parser("label", help="show/change this machine's label"); common(lb); lb.add_argument("name", nargs="?")
    se = sub.add_parser("secret", help="save the pairing code (the shared secret), asking with hidden input (or generate one with --generate)"); common(se)
    se.add_argument("--generate", action="store_true")
    st = common(sub.add_parser("setup", help="interactive pairing: asks for a name, the pairing code and the other computer's address; starts the relay"))
    st.add_argument("--label"); st.add_argument("--autostart", action="store_true", help="start automatically at login (without asking)")
    st.add_argument("--no-start", action="store_true", help="only write the config, don't start the relay")
    sk = sub.add_parser("skill", help="install or refresh the Claude Code skill (~/.claude/skills/peerlink)")
    sk.add_argument("action", nargs="?", choices=["install", "status"], default="install")
    sub.add_parser("config", help="show the config (secret masked)")
    sub.add_parser("clean", help="delete stale proxy records")
    au = common(sub.add_parser("autostart", help="start automatically at login (macOS launchd, Linux systemd --user, Windows Startup folder): on | off | status"))
    au.add_argument("action", choices=["on", "off", "status"])
    common(sub.add_parser("update", help="update peerlink (git pull, or the brew/scoop command for package installs) and refresh the install"))
    common(sub.add_parser("doctor", help="check the environment: python, config, relay, peers, firewall, stale proxies"))

    p = sub.add_parser("proxy")
    for f in ("--name", "--remote-host", "--remote-name", "--remote-label", "--local-host", "--label"): p.add_argument(f, required=True)
    p.add_argument("--secret", help="(internal) normally supplied through the PEERLINK_SECRET environment variable")
    p.add_argument("--remote-port", type=int, required=True); p.add_argument("--remote-pid", type=int, required=True)
    p.add_argument("--local-port", type=int, required=True); p.add_argument("--interval", type=float, default=5)

    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    {"up": cmd_up, "down": cmd_down, "restart": cmd_restart, "who": cmd_who, "send": cmd_send, "clean": cmd_clean,
     "doctor": cmd_doctor, "autostart": cmd_autostart, "update": cmd_update, "peer": cmd_peer, "label": cmd_label,
     "secret": cmd_secret, "config": cmd_config, "setup": cmd_setup, "skill": cmd_skill, "proxy": lambda a, c: cmd_proxy(a)}[a.cmd](a, cfg)


if __name__ == "__main__":
    main()
