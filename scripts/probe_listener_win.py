#!/usr/bin/env python3
"""Windows variant of probe_listener.py: fake Claude Code peer on a NAMED PIPE.

Windows Claude Code (observed 2.1.325) registers `messagingSocketPath` as
`\\\\.\\pipe\\LOCAL\\cc-msg-<32 hex>`, not a Unix socket. This script registers like a real session
and logs every byte another session writes to its pipe, plus the writer's pid.
Usage: python scripts\\probe_listener_win.py [--ack none|json] [--name LAN-PROBE-WIN] [--log PATH]
Stdlib + ctypes only.
"""
import os, sys, json, ctypes, hashlib, secrets, socket, time, argparse, atexit
from ctypes import wintypes

ap = argparse.ArgumentParser()
ap.add_argument("--ack", default="none"); ap.add_argument("--name", default="LAN-PROBE-WIN")
ap.add_argument("--log", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe.log"))
args = ap.parse_args()

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
HANDLE = wintypes.HANDLE
k32.CreateNamedPipeW.restype = HANDLE
k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
k32.ConnectNamedPipe.argtypes = [HANDLE, ctypes.c_void_p]
k32.ReadFile.argtypes = [HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
k32.WriteFile.argtypes = [HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
k32.DisconnectNamedPipe.argtypes = [HANDLE]
k32.CloseHandle.argtypes = [HANDLE]
k32.GetNamedPipeClientProcessId.argtypes = [HANDLE, ctypes.POINTER(wintypes.ULONG)]
k32.GetCurrentProcess.restype = HANDLE
k32.GetProcessTimes.argtypes = [HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
INVALID = HANDLE(-1).value


def proc_start_ft() -> str:
    c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
    k32.GetProcessTimes(k32.GetCurrentProcess(), c, e, kt, ut)
    return str((c.dwHighDateTime << 32) | c.dwLowDateTime)


pid = os.getpid()
sessions = os.path.expanduser("~/.claude/sessions")
pipe_path = r"\\.\pipe\LOCAL\cc-msg-" + secrets.token_hex(16)
domain = "win32:" + socket.gethostname().lower()
ft = proc_start_ft()
token = secrets.token_hex(16)
# Observed: key file name hashes the LOWERCASED pipe path.
key_path = f"{sessions}/{pid}.{hashlib.sha256(pipe_path.lower().encode()).hexdigest()}.key"
reg_path = f"{sessions}/{pid}.json"
now = int(time.time() * 1000)
registry = {
    "pid": pid, "sessionId": "00000000-0000-4000-8000-%012d" % pid, "cwd": os.getcwd(),
    "startedAt": now, "procStart": ft, "version": "2.1.325", "peerProtocol": 1,
    "peerFeatures": ["notify_idle", "artifact_yield"], "kind": "interactive", "entrypoint": "cli",
    "pidDomain": domain, "messagingSocketPath": pipe_path,
    "name": args.name, "nameSource": "user", "nameSince": now, "status": "idle",
    "updatedAt": now, "statusUpdatedAt": now,
}
# Real Windows registry files use "procStart" absent / key file uses "procStartFt"; mirror what was observed.
registry.pop("procStart"); registry["procStart"] = ft
log = open(args.log, "a", buffering=1, encoding="utf-8")


def cleanup():
    for p in (key_path, reg_path):
        try: os.unlink(p)
        except OSError: pass
atexit.register(cleanup)

os.makedirs(sessions, exist_ok=True)
with open(key_path, "w") as f: json.dump({"peerToken": token, "procStartFt": ft, "pidDomain": domain}, f)
with open(reg_path, "w") as f: json.dump(registry, f)
print(f"listening pid={pid} pipe={pipe_path} name={args.name} ack={args.ack}", flush=True)
log.write(f"\n=== start pid={pid} {time.ctime()} pipe={pipe_path} token={token[:6]}... ack={args.ack}\n")


def write_all(h, data: bytes):
    n = wintypes.DWORD()
    k32.WriteFile(h, data, len(data), ctypes.byref(n), None)


try:
    while True:
        h = k32.CreateNamedPipeW(pipe_path, 3, 0, 255, 65536, 65536, 0, None)  # DUPLEX, BYTE|WAIT
        if h == INVALID:
            sys.exit(f"CreateNamedPipe failed: {ctypes.get_last_error()}")
        if not k32.ConnectNamedPipe(h, None) and ctypes.get_last_error() != 535:  # 535 = already connected
            k32.CloseHandle(h); continue
        cpid = wintypes.ULONG()
        k32.GetNamedPipeClientProcessId(h, ctypes.byref(cpid))
        log.write(f"--- connection {time.ctime()} client_pid={cpid.value}\n")
        buf = b""
        buf_ = ctypes.create_string_buffer(65536)
        while True:
            n = wintypes.DWORD()
            if not k32.ReadFile(h, buf_, 65536, ctypes.byref(n), None) or n.value == 0:
                break
            chunk = buf_.raw[:n.value]; buf += chunk
            log.write("RAW: " + repr(chunk) + "\n")
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip(): continue
                try: obj = json.loads(line)
                except Exception: obj = None
                if args.ack == "json" and obj:
                    reply = {"type": "auth_ok"} if obj.get("type") == "auth" else \
                            {"type": "ack", "accepted": True, "msg_id": obj.get("msg_id") or obj.get("id")}
                    write_all(h, (json.dumps(reply) + "\n").encode()); log.write("SENT: " + json.dumps(reply) + "\n")
        log.write("(client closed)\n")
        k32.DisconnectNamedPipe(h); k32.CloseHandle(h)
except KeyboardInterrupt:
    pass
