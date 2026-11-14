#!/usr/bin/env python3
"""Makbuz (peer_message_status) dönüş yolu testi. macOS, Linux ve Windows'ta çalışır.

Gerçek Claude ve gerçek kayıt defteri gerekmez: relay, proxy'ler ve iki sahte oturum geçici bir dizinde
(PEERLINK_SESS_DIR / PEERLINK_SOCK_DIR) çalışır, çıkışta hepsi silinir. ~/.claude ve /tmp/cc-socks'a dokunulmaz.
Taşıma (Unix socket / Windows named pipe) relay'in kendi platform katmanından gelir (relay.ipc_*), yani test
üretimle aynı kodu sınar. Windows'ta pipe adları rastgele olduğundan gerçek pipe'larla çakışmaz.

Sahte alıcı ("recv") gerçek Claude Code'un makbuz davranışını taklit eder: mesajı getiren bağlantının pid'ini
kaydeder ve makbuzu `from` adresine yazarken oradaki dinleyicinin AYNI pid olmasını şart koşar (değilse yazmaz,
"wrong-endpoint" kaydeder). Senaryo mesaj metninden seçilir: HOLD, DENY, DROP, PING.

Kullanım: python3 scripts/receipt_test.py        (çıkış kodu 0 = hepsi geçti)
"""
import http.client, json, os, secrets, shutil, socket, subprocess, sys, tempfile, threading, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("PEERLINK_REPO") or os.path.dirname(HERE)  # başka bir kopyayı sınamak için
sys.path.insert(0, REPO)
from peerlink import relay  # noqa: E402  (platform katmanı: ipc_*, key_path_for, proc_start, ...)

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


# ------------------------------------------------------------------ sahte oturum (alt süreç)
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
        listener = relay.peer_pid(c)  # Unix: öbür ucun pid'i; Windows istemci tarafında bilinmez -> None (denetim atlanır)
        if expect_pid is not None and listener is not None and listener != expect_pid:  # gerçek Claude'un denetimi
            emit(ev="wrong-endpoint", expected=expect_pid, listener=listener); c.close(); return
        tpid = None
        for fn in os.listdir(sess):  # hedef pid'i registry'den bul (pipe adından çıkarılamaz)
            if fn.endswith(".json"):
                try: r = relay.read_json(f"{sess}/{fn}")
                except ValueError: continue
                if relay.same_endpoint(r.get("messagingSocketPath"), target_sock): tpid = r["pid"]
        tok = token_of(sess, tpid, target_sock)
        c.sendall((json.dumps({"type": "auth", "token": tok}) + "\n" + json.dumps(frame) + "\n").encode())
        time.sleep(0.15)  # gerçek Claude gibi bağlantıyı kısa süre açık tut (alıcı pid'i okuyabilsin)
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
        threading.Thread(target=handle, args=(c, relay.peer_pid(c)), daemon=True).start()  # pid'i hemen oku (gerçek Claude gibi)


# ------------------------------------------------------------------ test
def main():
    tmp = tempfile.mkdtemp(prefix="plt-")
    sess, socks = f"{tmp}/s", f"{tmp}/k"; os.makedirs(sess); os.makedirs(socks, mode=0o700)
    env = {**os.environ, "PEERLINK_SESS_DIR": sess, "PEERLINK_SOCK_DIR": socks, "PEERLINK_SECRET": SECRET}
    relay.SESS_DIR, relay.SOCK_DIR = sess, socks  # bu süreçte de (alt süreçler env'den okur) gerçek dizinlere dokunma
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
        """Gönderen oturumun Claude'u gibi: `recv` proxy'sinin uç noktasına kullanıcı çerçevesi yaz."""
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
        wait_for(healthy, "relay açılmadı", 10)
        for n in ("sender", "recv"):
            procs.append(subprocess.Popen([sys.executable, os.path.abspath(__file__), "--fake", n, f"{tmp}/{n}.log"], env=env))
        wait_for(lambda: reg("t/sender") and reg("t/recv"), "proxy'ler görünmedi (relay.log'a bak)", 25)
        p_s, p_r = reg("t/sender"), reg("t/recv")
        time.sleep(0.5)

        # 1) HOLD: alıcı önce "held", sonra "delivered" makbuzu yollar
        m1 = send_as_sender("HOLD me")
        got = wait_for(lambda: [e for e in frames("recv", "user") if e["frame"]["msg_id"] == m1], "kullanıcı çerçevesi alıcıya ulaşmadı")[0]
        check("mesaj alıcıya ulaştı, from = göndericinin proxy'si", relay.same_endpoint(got["frame"]["from"], f"uds:{p_s['messagingSocketPath']}"), got["frame"]["from"])
        check("alıcıya, from'u tutan proxy süreci bağlandı (pid kısıtı)", got["peer_pid"] == p_s["pid"], f"bağlanan {got['peer_pid']}, proxy {p_s['pid']}")
        wait_for(lambda: len(statuses(m1)) >= 2, "held+delivered makbuzları göndericiye ulaşmadı")
        st = statuses(m1)
        check("makbuz sırası: held, delivered", [f["status"] for f in st] == ["held", "delivered"], [f["status"] for f in st])
        check("makbuz control çerçevesi ve eylem doğru", all(f["type"] == "control" and f["action"] == "peer_message_status" for f in st))
        check("makbuz from = alıcının proxy'si", all(relay.same_endpoint(f["from"], f"uds:{p_r['messagingSocketPath']}") for f in st), st[0]["from"])
        check("makbuz reason alanı korundu", st[0].get("reason") == "test held", st[0].get("reason"))

        # 2) DENY
        m2 = send_as_sender("DENY me")
        wait_for(lambda: statuses(m2), "denied makbuzu ulaşmadı")
        check("denied makbuzu iletildi", [f["status"] for f in statuses(m2)] == ["denied"])

        # 3) DROP: dropped_msg_ids ve drop_reason korunur
        m3 = send_as_sender("DROP me")
        wait_for(lambda: statuses(m3), "dropped makbuzu ulaşmadı")
        d = statuses(m3)[0]
        check("dropped makbuzu: drop_reason ve dropped_msg_ids korundu",
              d["status"] == "dropped" and d.get("drop_reason") == "queue-full" and d.get("dropped_msg_ids") == [m3, "other-id"], d)

        # 4) cevap yolu hâlâ çalışıyor (PING -> PONG) ve alıcı hiç wrong-endpoint görmedi
        m4 = send_as_sender("PING")
        pong = wait_for(lambda: [e for e in frames("sender", "user") if "PONG" in e["frame"]["message"]["content"]], "PONG gelmedi")[0]["frame"]
        check("cevap göndericiye ulaştı, from = alıcının proxy'si",
              relay.same_endpoint(pong["from"], f"uds:{p_r['messagingSocketPath']}") and 'from-name="t/recv"' in pong["message"]["content"], pong["from"])
        check("hiçbir makbuz wrong-endpoint ile reddedilmedi", not [e for e in events("recv") if e["ev"] == "wrong-endpoint"])

        # 5) makbuz olmayan control çerçeveleri iletilmez
        n_before = len(frames("sender", "control"))
        tok = token_of(sess, p_r["pid"], p_r["messagingSocketPath"])
        c = relay.ipc_connect(p_r["messagingSocketPath"], 5)
        rename = {"type": "control", "action": "rename", "name": "x", "from": f"uds:{reg('sender')['messagingSocketPath']}"}
        c.sendall((json.dumps({"type": "auth", "token": tok}) + "\n" + json.dumps(rename) + "\n").encode())
        time.sleep(0.15); c.close()
        time.sleep(1.5)
        check("rename gibi makbuz olmayan control çerçevesi iletilmedi", len(frames("sender", "control")) == n_before)

        # 6) zarif durdurma: POST /shutdown relay'i kapatır ve proxy kayıtlarını siler (her platformda sinyalsiz yol)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", "/shutdown", body=b"{}", headers={relay.SECRET_HEADER: SECRET}); ok = c.getresponse().status == 200
        gone = False
        for _ in range(40):
            if not healthy(): gone = True; break
            time.sleep(0.25)
        time.sleep(1)
        left = [fn for fn in os.listdir(sess) if fn.endswith(".json") and (relay.read_json(f"{sess}/{fn}") or {}).get(relay.PROXY_MARK)]
        check("POST /shutdown relay'i durdurdu", ok and gone)
        check("durdurulunca proxy kayıt dosyaları silindi", not left, left)
    except Exception as e:
        results.append(False); print(f"FAIL  {type(e).__name__}: {e}")
        try: print("--- relay.log (son 15 satır) ---\n" + "".join(open(f"{tmp}/relay.log", encoding="utf-8", errors="replace").readlines()[-15:]))
        except OSError: pass
    finally:
        for p in procs: p.terminate()
        for p in procs:
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill()
        time.sleep(0.5)
        for fn in os.listdir(sess):  # relay'in terminate ettiği proxy'lerden artakalan olursa
            if fn.endswith(".json"):
                try: relay.kill_pid(relay.read_json(f"{sess}/{fn}")["pid"])
                except (OSError, ValueError, KeyError): pass
        time.sleep(0.3)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{sum(results)}/{len(results)} geçti")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake":
        run_fake(sys.argv[2], sys.argv[3])
    else:
        sys.exit(main())
