#!/usr/bin/env python3
"""Receipt (peer_message_status) return-path test. Runs on macOS, Linux and Windows.

No real Claude and no real registry needed: the relay, the proxies and two fake sessions run in a temporary directory
(PEERLINK_SESS_DIR / PEERLINK_SOCK_DIR) and everything is removed on exit. ~/.claude and /tmp/cc-socks are not touched.
The transport (Unix socket / Windows named pipe) comes from the relay's own platform layer (relay.ipc_*), so the test
exercises the same code as production. On Windows pipe names are random, so they can't collide with real pipes.

The fake recipient ("recv") imitates real Claude Code's receipt behavior: it records the pid of the connection that
brought the message and, when it writes the receipt to the `from` address, requires the listener there to have the SAME
pid (otherwise it doesn't write and records "wrong-endpoint"). The scenario is picked from the message text: HOLD, DENY,
DROP, PING.

Usage: python3 scripts/receipt_test.py        (exit code 0 = all passed)
"""
import http.client, json, os, secrets, shutil, socket, subprocess, sys, tempfile, threading, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("PEERLINK_REPO") or os.path.dirname(HERE)  # to test another copy
sys.path.insert(0, REPO)
from peerlink import relay  # noqa: E402  (platform layer: ipc_*, key_path_for, proc_start, ...)

SECRET = "receipt-test"

BOOT = """
import argparse, sys
sys.path.insert(0, sys.argv[1])
from peerlink import relay
a = argparse.Namespace(secret=%r, peer=["127.0.0.1:" + sys.argv[2]], port=int(sys.argv[2]), bind="127.0.0.1",
                       label="t", interval=1.0, advertise="127.0.0.1")
relay.Relay(a).serve()
""" % SECRET


def wrap(text, from_sock, from_name):
    return (f'<cross-session-message from="uds:{from_sock}" from-session="x" from-name="{from_name}" '
            f'from-mode="prompting">\n{text}\n</cross-session-message>')


def token_of(sess, pid, sock):
    return relay.read_json(relay.key_path_for(pid, sock))["peerToken"]


# ------------------------------------------------------------------ fake session (child process)
def run_fake(name, logpath):
    sess = os.environ["PEERLINK_SESS_DIR"]
    pid = os.getpid(); sock_path = relay.ipc_endpoint(pid); token = secrets.token_hex(16)
    ps = relay.proc_start(pid)
    now = int(time.time() * 1000)
    log = open(logpath, "a", buffering=1, encoding="utf-8"); lock = threading.Lock()

    def emit(**kw):
        with lock: log.write(json.dumps(kw) + "\n")

    srv = relay.ipc_listen(sock_path)
    relay.write_json(relay.key_path_for(pid, sock_path), {"peerToken": token, relay.KEY_START_FIELD: ps, "pidDomain": relay.pid_domain()})
    relay.write_json(f"{sess}/{pid}.json", {
        "pid": pid, "sessionId": str(uuid.uuid4()), "cwd": os.getcwd(), "startedAt": now, "procStart": ps,
        "version": "2.1.296", "peerProtocol": 1, "peerFeatures": ["reply_across_default_dirs"],
        "kind": "interactive", "entrypoint": "cli", "pidDomain": relay.pid_domain(), "messagingSocketPath": sock_path,
        "name": name, "nameSource": "user", "nameSince": now, "status": "idle", "updatedAt": now, "statusUpdatedAt": now})

    def send(target_sock, frame, expect_pid=None):
        c = relay.ipc_connect(target_sock, 5)
        listener = relay.peer_pid(c)  # Unix: the other end's pid; unknown on the Windows client side -> None (check skipped)
        if expect_pid is not None and listener is not None and listener != expect_pid:  # real Claude's check
            emit(ev="wrong-endpoint", expected=expect_pid, listener=listener); c.close(); return
        tpid = None
        for fn in os.listdir(sess):  # find the target pid in the registry (it can't be derived from the pipe name)
            if fn.endswith(".json"):
                try: r = relay.read_json(f"{sess}/{fn}")
                except ValueError: continue
                if relay.same_endpoint(r.get("messagingSocketPath"), target_sock): tpid = r["pid"]
        tok = token_of(sess, tpid, target_sock)
        c.sendall((json.dumps({"type": "auth", "token": tok}) + "\n" + json.dumps(frame) + "\n").encode())
        time.sleep(0.15)  # keep the connection open briefly, like real Claude (so the recipient can read the pid)
        c.close()

    def react(frame, conn_pid):
        text, back = frame["message"]["content"], frame["from"].removeprefix("uds:")
        def receipt(status, **extra):
            send(back, {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "control", "action": "peer_message_status",
                        "status": status, "reason": f"test {status}", "from": f"uds:{sock_path}",
                        "orig_msg_id": frame["msg_id"], **extra}, expect_pid=conn_pid)
        if "HOLD" in text: receipt("held"); time.sleep(0.5); receipt("delivered")
        elif "DENY" in text: receipt("denied")
        elif "DROP" in text: receipt("dropped", drop_reason="queue-full", dropped_msg_ids=[frame["msg_id"], "other-id"])
        elif "PING" in text:
            send(back, {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "user", "priority": "next", "from": f"uds:{sock_path}",
                        "message": {"role": "user", "content": wrap("PONG", sock_path, name)}})

    def handle(conn, conn_pid):
        conn.settimeout(5); buf = b""; authed = False
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk: break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip(): continue
                    obj = json.loads(line)
                    if obj.get("type") == "auth": authed = obj.get("token") == token; continue
                    if not authed: continue
                    emit(ev="frame", peer_pid=conn_pid, frame=obj)
                    if name == "recv" and obj.get("type") == "user": react(obj, conn_pid)
        except (socket.timeout, OSError, ValueError, KeyError) as e:
            emit(ev="handler-error", error=repr(e))
        finally:
            conn.close()

    while True:
        c = srv.accept()
        threading.Thread(target=handle, args=(c, relay.peer_pid(c)), daemon=True).start()  # read the pid right away (like real Claude)


# ------------------------------------------------------------------ test
def main():
    tmp = tempfile.mkdtemp(prefix="plt-")
    sess, socks = f"{tmp}/s", f"{tmp}/k"; os.makedirs(sess); os.makedirs(socks, mode=0o700)
    env = {**os.environ, "PEERLINK_SESS_DIR": sess, "PEERLINK_SOCK_DIR": socks, "PEERLINK_SECRET": SECRET}
    relay.SESS_DIR, relay.SOCK_DIR = sess, socks  # in this process too (child processes read the env): don't touch the real directories
    procs, results = [], []
    with socket.socket() as s: s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]

    def reg(name):
        for fn in os.listdir(sess):
            if fn.endswith(".json"):
                try: r = relay.read_json(f"{sess}/{fn}")
                except ValueError: continue
                if r.get("name") == name: return r

    def events(name):
        try: return [json.loads(l) for l in open(f"{tmp}/{name}.log", encoding="utf-8")]
        except FileNotFoundError: return []

    def frames(name, kind=None):
        return [e for e in events(name) if e["ev"] == "frame" and (kind is None or e["frame"].get("type") == kind)]

    def wait_for(fn, what, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v: return v
            time.sleep(0.2)
        raise TimeoutError(what)

    def check(name, cond, detail=""):
        results.append(bool(cond)); print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))

    def send_as_sender(text):
        """Like the sender session's Claude: write a user frame to the endpoint of the `recv` proxy."""
        proxy, me = reg("t/recv"), reg("sender"); mid = str(uuid.uuid4())
        tok = token_of(sess, proxy["pid"], proxy["messagingSocketPath"])
        frame = {"msgV": 1, "msg_id": mid, "type": "user", "priority": "next", "from": f"uds:{me['messagingSocketPath']}",
                 "message": {"role": "user", "content": wrap(text, me["messagingSocketPath"], "sender")}}
        c = relay.ipc_connect(proxy["messagingSocketPath"], 5)
        c.sendall((json.dumps({"type": "auth", "token": tok}) + "\n" + json.dumps(frame) + "\n").encode()); time.sleep(0.15); c.close()
        return mid

    def statuses(mid):
        return [e["frame"] for e in frames("sender", "control") if e["frame"].get("orig_msg_id") == mid]

    try:
        procs.append(subprocess.Popen([sys.executable, "-c", BOOT, REPO, str(port)], env=env,
                                      stdout=open(f"{tmp}/relay.log", "w"), stderr=subprocess.STDOUT))
        def healthy():
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1); c.request("GET", "/health"); return c.getresponse().status == 200
            except OSError: return False
        wait_for(healthy, "relay did not start", 10)
        for n in ("sender", "recv"):
            procs.append(subprocess.Popen([sys.executable, os.path.abspath(__file__), "--fake", n, f"{tmp}/{n}.log"], env=env))
        wait_for(lambda: reg("t/sender") and reg("t/recv"), "proxies did not appear (see relay.log)", 25)
        p_s, p_r = reg("t/sender"), reg("t/recv")
        time.sleep(0.5)

        # 1) HOLD: the recipient first sends a "held" receipt, then "delivered"
        m1 = send_as_sender("HOLD me")
        got = wait_for(lambda: [e for e in frames("recv", "user") if e["frame"]["msg_id"] == m1], "user frame did not reach the recipient")[0]
        check("message reached the recipient, from = the sender's proxy", relay.same_endpoint(got["frame"]["from"], f"uds:{p_s['messagingSocketPath']}"), got["frame"]["from"])
        check("the proxy process holding `from` connected to the recipient (pid constraint)", got["peer_pid"] == p_s["pid"], f"connected {got['peer_pid']}, proxy {p_s['pid']}")
        wait_for(lambda: len(statuses(m1)) >= 2, "held+delivered receipts did not reach the sender")
        st = statuses(m1)
        check("receipt order: held, delivered", [f["status"] for f in st] == ["held", "delivered"], [f["status"] for f in st])
        check("receipt is a control frame with the right action", all(f["type"] == "control" and f["action"] == "peer_message_status" for f in st))
        check("receipt from = the recipient's proxy", all(relay.same_endpoint(f["from"], f"uds:{p_r['messagingSocketPath']}") for f in st), st[0]["from"])
        check("receipt reason field preserved", st[0].get("reason") == "test held", st[0].get("reason"))

        # 2) DENY
        m2 = send_as_sender("DENY me")
        wait_for(lambda: statuses(m2), "denied receipt did not arrive")
        check("denied receipt forwarded", [f["status"] for f in statuses(m2)] == ["denied"])

        # 3) DROP: dropped_msg_ids and drop_reason are preserved
        m3 = send_as_sender("DROP me")
        wait_for(lambda: statuses(m3), "dropped receipt did not arrive")
        d = statuses(m3)[0]
        check("dropped receipt: drop_reason and dropped_msg_ids preserved",
              d["status"] == "dropped" and d.get("drop_reason") == "queue-full" and d.get("dropped_msg_ids") == [m3, "other-id"], d)

        # 4) the reply path still works (PING -> PONG) and the recipient never saw wrong-endpoint
        m4 = send_as_sender("PING")
        pong = wait_for(lambda: [e for e in frames("sender", "user") if "PONG" in e["frame"]["message"]["content"]], "PONG did not arrive")[0]["frame"]
        check("reply reached the sender, from = the recipient's proxy",
              relay.same_endpoint(pong["from"], f"uds:{p_r['messagingSocketPath']}") and 'from-name="t/recv"' in pong["message"]["content"], pong["from"])
        check("no receipt was rejected with wrong-endpoint", not [e for e in events("recv") if e["ev"] == "wrong-endpoint"])

        # 5) control frames that are not receipts are not forwarded
        n_before = len(frames("sender", "control"))
        tok = token_of(sess, p_r["pid"], p_r["messagingSocketPath"])
        c = relay.ipc_connect(p_r["messagingSocketPath"], 5)
        rename = {"type": "control", "action": "rename", "name": "x", "from": f"uds:{reg('sender')['messagingSocketPath']}"}
        c.sendall((json.dumps({"type": "auth", "token": tok}) + "\n" + json.dumps(rename) + "\n").encode())
        time.sleep(0.15); c.close()
        time.sleep(1.5)
        check("a non-receipt control frame such as rename was not forwarded", len(frames("sender", "control")) == n_before)

        # 6) graceful stop: POST /shutdown stops the relay and deletes the proxy records (signal-free path on every platform)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", "/shutdown", body=b"{}", headers={relay.SECRET_HEADER: SECRET}); ok = c.getresponse().status == 200
        gone = False
        for _ in range(40):
            if not healthy(): gone = True; break
            time.sleep(0.25)
        time.sleep(1)
        left = [fn for fn in os.listdir(sess) if fn.endswith(".json") and (relay.read_json(f"{sess}/{fn}") or {}).get(relay.PROXY_MARK)]
        check("POST /shutdown stopped the relay", ok and gone)
        check("proxy record files were deleted on shutdown", not left, left)
    except Exception as e:
        results.append(False); print(f"FAIL  {type(e).__name__}: {e}")
        try: print("--- relay.log (last 15 lines) ---\n" + "".join(open(f"{tmp}/relay.log", encoding="utf-8", errors="replace").readlines()[-15:]))
        except OSError: pass
    finally:
        for p in procs: p.terminate()
        for p in procs:
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill()
        time.sleep(0.5)
        for fn in os.listdir(sess):  # in case proxies terminated by the relay left anything behind
            if fn.endswith(".json"):
                try: relay.kill_pid(relay.read_json(f"{sess}/{fn}")["pid"])
                except (OSError, ValueError, KeyError): pass
        time.sleep(0.3)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake":
        run_fake(sys.argv[2], sys.argv[3])
    else:
        sys.exit(main())
