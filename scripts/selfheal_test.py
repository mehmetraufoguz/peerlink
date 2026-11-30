#!/usr/bin/env python3
"""Kendi kendini izleme/onarma testi: relay'in `peerlink restart` gerektirmeden toparlandığını doğrular.
macOS, Linux ve Windows'ta çalışır; gerçek Claude, gerçek kayıt defteri, gerçek ağ ve çalışan relay gerekmez.

Her senaryo kendi geçici dizininde (PEERLINK_SESS_DIR / PEERLINK_SOCK_DIR) kendi relay'ini ve sahte oturumlarını
(scripts/receipt_test.py --fake) çalıştırır; çıkışta hepsi silinir. Relay'in ağ katmanı test edilebilsin diye alt
süreçte `detect_local_ip` bir dosyadan okunur (ağ değişimini taklit eder), bekçi ve proxy bekleme süreleri kısaltılır.

Senaryolar:
  A  yerel IP değişimi (advertise güncellenir, proxy'ler yeniden kurulur), ağ kaybı (gereksiz churn yok),
     bozuk proxy (kayıt / socket silindi) yeniden doğar, takılan izleme döngüsü bekçi tarafından yenilenir
  B  eşe config'teki adresle ulaşılamıyor: eşin kendi isteğinden IP öğrenilir, relay yeniden başlayınca hatırlanan IP kullanılır
  C  bozuk yanıt veren bir eş izleme döngüsünü öldürmez
  D  uyku/askıdan dönüş algılanır ve eşler bekletmeden yoklanır

Kullanım: python3 scripts/selfheal_test.py        (çıkış kodu 0 = hepsi geçti)
"""
import http.server, json, os, shutil, socket, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("PEERLINK_REPO") or os.path.dirname(HERE)
sys.path.insert(0, REPO)
from peerlink import relay  # noqa: E402

SECRET = "selfheal-test"
DEAD = "192.0.2.1"  # TEST-NET-1: hiçbir yerde yönlendirilmez, bağlantı asla kurulmaz

BOOT = """
import argparse, json, os, sys, time
sys.path.insert(0, sys.argv[1])
from peerlink import relay
cfg = json.loads(sys.argv[2])
relay.detect_local_ip = lambda toward=None: (open(cfg["ipfile"]).read().strip() or None)   # ağ değişimini taklit et
relay.Relay.PROXY_GRACE = 2.0; relay.Relay.WATCH_EVERY = 1.0; relay.Relay.STALL_LIMIT = 4.0
_tick = relay.Relay.tick
def tick(self):
    if os.path.exists(cfg["hang"]):          # bayrak varsa döngüyü bir kez sonsuza dek tak
        os.unlink(cfg["hang"]); time.sleep(3600)
    _tick(self)
relay.Relay.tick = tick
a = argparse.Namespace(secret=%r, peer=cfg["peers"], port=cfg["port"], bind="127.0.0.1", label="t", interval=1.0,
                       advertise="127.0.0.1", advertise_pinned=False, state_path=cfg["state"])
relay.Relay(a).serve()
""" % SECRET

results = []


def check(name, cond, detail=""):
    results.append(bool(cond)); print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))


def wait_for(fn, what, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try: v = fn()
        except Exception: v = None
        if v: return v
        time.sleep(0.25)
    raise TimeoutError(what)


def free_port():
    with socket.socket() as s: s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class Scenario:
    """Kendi dizinleri, relay'i ve sahte oturumları olan yalıtılmış ortam."""

    def __init__(self, name):
        self.tmp = tempfile.mkdtemp(prefix=f"plh-{name}-")
        self.sess, self.socks = f"{self.tmp}/s", f"{self.tmp}/k"
        os.makedirs(self.sess); os.makedirs(self.socks, mode=0o700)
        self.env = {**os.environ, "PEERLINK_SESS_DIR": self.sess, "PEERLINK_SOCK_DIR": self.socks, "PEERLINK_SECRET": SECRET}
        relay.SESS_DIR, relay.SOCK_DIR = self.sess, self.socks  # bu süreçte de gerçek dizinlere dokunma
        self.procs, self.relay_proc = [], None
        self.port = free_port()
        self.ipfile, self.hang, self.state = f"{self.tmp}/ip", f"{self.tmp}/hang", f"{self.tmp}/state.json"
        self.set_ip("10.1.1.1")

    def set_ip(self, ip):
        with open(self.ipfile, "w") as f: f.write(ip)

    def start_relay(self, peers):
        cfg = {"peers": peers, "port": self.port, "ipfile": self.ipfile, "hang": self.hang, "state": self.state}
        self.relay_proc = subprocess.Popen([sys.executable, "-c", BOOT, REPO, json.dumps(cfg)], env=self.env,
                                           stdout=open(f"{self.tmp}/relay.log", "a"), stderr=subprocess.STDOUT)
        wait_for(lambda: self.status(), "relay açılmadı", 10)

    def stop_relay(self):
        self.relay_proc.terminate()
        try: self.relay_proc.wait(timeout=8)
        except subprocess.TimeoutExpired: self.relay_proc.kill()

    def start_fakes(self, *names):
        for n in names:
            self.procs.append(subprocess.Popen([sys.executable, os.path.join(HERE, "receipt_test.py"), "--fake", n, f"{self.tmp}/{n}.log"], env=self.env))

    def status(self):
        return relay.http_json("127.0.0.1", self.port, SECRET, "GET", "/status", timeout=2)

    def reg(self, name):
        for fn in os.listdir(self.sess):
            if fn.endswith(".json"):
                try: r = relay.read_json(f"{self.sess}/{fn}")
                except ValueError: continue
                if r.get("name") == name: return r

    def log(self):
        try: return open(f"{self.tmp}/relay.log", encoding="utf-8", errors="replace").read()
        except OSError: return ""

    def cleanup(self):
        for p in [self.relay_proc, *self.procs]:
            if p: p.terminate()
        for p in [self.relay_proc, *self.procs]:
            if p:
                try: p.wait(timeout=5)
                except subprocess.TimeoutExpired: p.kill()
        time.sleep(0.5)
        for fn in os.listdir(self.sess):  # relay'in terminate ettiği proxy'lerden artakalan olursa
            if fn.endswith(".json"):
                try: relay.kill_pid(relay.read_json(f"{self.sess}/{fn}")["pid"])
                except (OSError, ValueError, KeyError): pass
        time.sleep(0.3)
        shutil.rmtree(self.tmp, ignore_errors=True)


def dump(sc, err):
    results.append(False); print(f"FAIL  {type(err).__name__}: {err}")
    print("--- relay.log (son 20 satır) ---\n" + "".join(sc.log().splitlines(True)[-20:]))


# ------------------------------------------------------------------ A: ağ değişimi, bozuk proxy, takılan döngü
def scenario_a():
    sc = Scenario("a")
    try:
        sc.start_relay([f"127.0.0.1:{sc.port}"])  # eş = kendisi (receipt_test ile aynı topoloji)
        sc.start_fakes("sender", "recv")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "proxy'ler görünmedi", 25)
        st = sc.status()
        check("A1 advertise ağdan tespit edildi ve otomatik izleniyor", st["advertise"] == "10.1.1.1" and st["advertise_auto"] and st["network"] is True, st)

        pids = {n: sc.reg(f"t/{n}")["pid"] for n in ("sender", "recv")}
        sc.set_ip("10.2.2.2")  # Wi-Fi değişti
        wait_for(lambda: sc.status()["advertise"] == "10.2.2.2", "yeni IP algılanmadı", 10)
        wait_for(lambda: all(sc.reg(f"t/{n}") and sc.reg(f"t/{n}")["pid"] != pids[n] for n in pids), "proxy'ler yeniden kurulmadı", 15)
        check("A2 IP değişince advertise güncellendi, proxy'ler yeni adresle yeniden kuruldu", True)
        check("A2 değişiklik log'da", "yerel adres değişti: 10.1.1.1 -> 10.2.2.2" in sc.log())

        pids = {n: sc.reg(f"t/{n}")["pid"] for n in pids}
        sc.set_ip("")  # ağ yok
        wait_for(lambda: sc.status()["network"] is False, "ağ kaybı algılanmadı", 10)
        time.sleep(3)
        st = sc.status()
        check("A3 ağ kaybında advertise korunur, proxy'lerde gereksiz churn olmaz",
              st["advertise"] == "10.2.2.2" and all(sc.reg(f"t/{n}") and sc.reg(f"t/{n}")["pid"] == pids[n] for n in pids), st)
        sc.set_ip("10.2.2.2")  # aynı adrese dönüş
        wait_for(lambda: sc.status()["network"] is True, "ağ dönüşü algılanmadı", 10)
        time.sleep(2)
        check("A4 aynı IP ile dönüşte proxy'ler yeniden kurulmaz", all(sc.reg(f"t/{n}")["pid"] == pids[n] for n in pids))

        # bozuk proxy: süreç yaşıyor ama kaydı / socket'i silinmiş (örn. temizlik betiği)
        old = sc.reg("t/sender")["pid"]
        os.unlink(f"{sc.sess}/{old}.json")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/sender")["pid"] != old, "kaydı silinen proxy yeniden doğmadı", 20)
        check("A5 oturum kaydı silinen proxy yeniden doğdu", "bozuk (oturum kaydı silinmiş)" in sc.log())
        if not relay.IS_WIN:
            r = sc.reg("t/recv"); old = r["pid"]
            os.unlink(r["messagingSocketPath"])
            wait_for(lambda: sc.reg("t/recv") and sc.reg("t/recv")["pid"] != old, "socket'i silinen proxy yeniden doğmadı", 20)
            check("A6 socket dosyası silinen proxy yeniden doğdu ve yeni socket yanıt veriyor",
                  relay.ipc_alive(sc.reg("t/recv")["messagingSocketPath"]))

        # takılan izleme döngüsü
        open(sc.hang, "w").close()
        wait_for(lambda: sc.status()["restarts"] >= 1, "bekçi takılan döngüyü yenilemedi", 15)
        time.sleep(2)
        st = sc.status()
        check("A7 takılan izleme döngüsü bekçi tarafından yenilendi ve tur atıyor", st["restarts"] >= 1 and st["tick_age"] < 3, st)
        victim = sc.reg("t/sender")["pid"]
        os.unlink(f"{sc.sess}/{victim}.json")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/sender")["pid"] != victim, "yenilenen döngü proxy onarmadı", 20)
        check("A8 yenilenen döngü onarım yapmaya devam ediyor", True)

        try: relay.http_json("127.0.0.1", sc.port, "yanlis", "GET", "/status", timeout=2); denied = False
        except RuntimeError as e: denied = "401" in str(e)
        check("A9 /status gizli anahtar ister", denied)
    except Exception as e:
        dump(sc, e)
    finally:
        sc.cleanup()


# ------------------------------------------------------------------ B: eşin adresi değişti
def scenario_b():
    sc = Scenario("b")
    try:
        entry = f"{DEAD}:{sc.port}"  # config'teki (artık geçersiz) adres
        relay.write_json(sc.state, {"peers": {entry: {"label": "t", "ips": []}}})  # önceki çalışmadan: etiket biliniyor, IP yok
        sc.start_relay([entry])
        sc.start_fakes("sender", "recv")
        wait_for(lambda: sc.status()["peers"][0]["up"] is False, "eş DOWN görünmedi", 15)
        check("B1 config'teki adres geçersizken eş DOWN ve nedeni raporlanıyor", sc.status()["peers"][0]["error"] != "")
        relay.http_json("127.0.0.1", sc.port, SECRET, "GET", "/sessions", ident="t")  # eşin kendi yoklaması: kimliğini bildirir
        wait_for(lambda: sc.status()["peers"][0]["up"] is True, "öğrenilen IP ile eşe ulaşılamadı", 30)
        st = sc.status()["peers"][0]
        check("B2 eşin isteğinden öğrenilen IP ile bağlandı (config adresi hâlâ geçersiz)", st["addr"] == "127.0.0.1" and st["label"] == "t", st)
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "öğrenilen adresle proxy'ler kurulmadı", 20)
        check("B3 öğrenilen adresle proxy'ler kuruldu", True)
        saved = relay.read_json(sc.state)["peers"][entry]
        check("B4 öğrenilen IP state dosyasına yazıldı", "127.0.0.1" in saved["ips"], saved)

        sc.stop_relay()  # relay yeniden başlar (örn. oturum açılışı): config adresi hâlâ ölü, ama IP hatırlanıyor
        sc.start_relay([entry])
        wait_for(lambda: sc.status()["peers"][0]["up"] is True, "yeniden başlayınca hatırlanan IP kullanılmadı", 20)
        check("B5 relay yeniden başlayınca hatırlanan IP ile hemen bağlandı", sc.status()["peers"][0]["addr"] == "127.0.0.1")
    except Exception as e:
        dump(sc, e)
    finally:
        sc.cleanup()


# ------------------------------------------------------------------ C: bozuk yanıt veren eş
def scenario_c():
    sc = Scenario("c")
    mode = ["junk-entries"]

    class Junk(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            body = {"junk-entries": {"label": "junk", "sessions": [1, "x", {"pid": 5}, None]},
                    "no-sessions": {"label": "junk", "sessions": "oops"}}[mode[0]]
            b = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    srv = http.server.HTTPServer(("127.0.0.1", 0), Junk)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        sc.start_relay([f"127.0.0.1:{sc.port}", f"127.0.0.1:{srv.server_address[1]}"])
        sc.start_fakes("sender", "recv")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "sağlam eşin proxy'leri görünmedi", 25)
        time.sleep(2)
        st = sc.status()
        junk = next(p for p in st["peers"] if p["label"] == "junk")
        check("C1 eksik/bozuk oturum kayıtları atlanır, sağlam eş çalışmaya devam eder", junk["up"] is True and st["tick_age"] < 3 and st["proxies"] == 2, st)
        mode[0] = "no-sessions"
        wait_for(lambda: next(p for p in sc.status()["peers"] if p["entry"].endswith(str(srv.server_address[1])))["up"] is False, "bozuk yanıt DOWN sayılmadı", 15)
        time.sleep(2)
        st = sc.status()
        check("C2 sessions alanı bozuk eş DOWN sayılır; döngü ölmez, öbür eşin proxy'leri durur", st["tick_age"] < 3 and st["proxies"] == 2, st)
        check("C3 bozuk yanıtlar yığın izi (Traceback) üretmedi", "Traceback" not in sc.log())
    except Exception as e:
        dump(sc, e)
    finally:
        srv.shutdown(); sc.cleanup()


# ------------------------------------------------------------------ D: uykudan dönüş
def scenario_d():
    tmp = tempfile.mkdtemp(prefix="plh-d-")
    relay.SESS_DIR = f"{tmp}/s"; os.makedirs(relay.SESS_DIR)
    try:
        import argparse
        a = argparse.Namespace(secret=SECRET, peer=["127.0.0.1:1"], port=free_port(), bind="127.0.0.1", label="t", interval=0.2,
                               advertise="127.0.0.1", advertise_pinned=True)
        r = relay.Relay(a); jump = [0.0]
        r.clock = lambda: time.time() + jump[0]
        threading.Thread(target=r.reconcile, daemon=True).start()
        p = r.peers[0]
        wait_for(lambda: p.up is False, "eş yoklanmadı", 5)
        p.next_try = time.time() + 1000  # uzun bir geri çekilmedeyiz
        time.sleep(0.6); frozen = p.fails
        time.sleep(0.6)
        check("D1 geri çekilme sürerken eş yoklanmaz", p.fails == frozen and r.wakes == 0, (p.fails, frozen))
        jump[0] += 3600  # makine bir saat uyudu: duvar saati sıçradı
        wait_for(lambda: r.wakes == 1, "uyanış algılanmadı", 5)
        wait_for(lambda: p.fails > frozen, "uyanınca eş beklemeden yoklanmadı", 5)
        check("D2 uykudan dönüş algılandı, geri çekilme sıfırlandı ve eş hemen yoklandı", True)
        r.gen += 1  # döngüyü bitir
    except Exception as e:
        results.append(False); print(f"FAIL  {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    for fn in (scenario_a, scenario_b, scenario_c, scenario_d): fn()
    print(f"\n{sum(results)}/{len(results)} geçti")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
