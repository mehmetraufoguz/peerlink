#!/usr/bin/env python3
"""Self-monitoring / self-repair test: verifies that the relay recovers without needing `peerlink restart`.
Runs on macOS, Linux and Windows; needs no real Claude, no real registry, no real network and no running relay.

Each scenario runs its own relay and fake sessions (scripts/receipt_test.py --fake) in its own temporary directory
(PEERLINK_SESS_DIR / PEERLINK_SOCK_DIR); everything is removed on exit. So that the relay's network layer can be tested,
`detect_local_ip` is read from a file in the child process (simulating a network change), and the watchdog and proxy
wait times are shortened.

Scenarios:
  A  local IP change (advertise is updated, proxies are rebuilt), network loss (no needless churn),
     a broken proxy (record / socket deleted) is respawned, a stalled monitor loop is renewed by the watchdog
  B  the peer can't be reached at the config address: its IP is learned from its own request, and the remembered IP is
     used after the relay restarts
  C  a peer that sends broken replies doesn't kill the monitor loop
  D  a return from sleep/suspend is detected and peers are polled without waiting

Usage: python3 scripts/selfheal_test.py        (exit code 0 = all passed)
"""
import http.server, json, os, shutil, socket, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("PEERLINK_REPO") or os.path.dirname(HERE)
sys.path.insert(0, REPO)
from peerlink import relay  # noqa: E402

SECRET = "selfheal-test"
DEAD = "192.0.2.1"  # TEST-NET-1: routed nowhere, a connection is never established

BOOT = """
import argparse, json, os, sys, time
sys.path.insert(0, sys.argv[1])
from peerlink import relay
cfg = json.loads(sys.argv[2])
relay.detect_local_ip = lambda toward=None: (open(cfg["ipfile"]).read().strip() or None)   # simulate a network change
relay.Relay.PROXY_GRACE = 2.0; relay.Relay.WATCH_EVERY = 1.0; relay.Relay.STALL_LIMIT = 4.0
_tick = relay.Relay.tick
def tick(self):
    if os.path.exists(cfg["hang"]):          # if the flag exists, hang the loop forever, once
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
    """An isolated environment with its own directories, relay and fake sessions."""

    def __init__(self, name):
        self.tmp = tempfile.mkdtemp(prefix=f"plh-{name}-")
        self.sess, self.socks = f"{self.tmp}/s", f"{self.tmp}/k"
        os.makedirs(self.sess); os.makedirs(self.socks, mode=0o700)
        self.env = {**os.environ, "PEERLINK_SESS_DIR": self.sess, "PEERLINK_SOCK_DIR": self.socks, "PEERLINK_SECRET": SECRET}
        relay.SESS_DIR, relay.SOCK_DIR = self.sess, self.socks  # in this process too: don't touch the real directories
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
        wait_for(lambda: self.status(), "relay did not start", 10)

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
        for fn in os.listdir(self.sess):  # in case proxies terminated by the relay left anything behind
            if fn.endswith(".json"):
                try: relay.kill_pid(relay.read_json(f"{self.sess}/{fn}")["pid"])
                except (OSError, ValueError, KeyError): pass
        time.sleep(0.3)
        shutil.rmtree(self.tmp, ignore_errors=True)


def dump(sc, err):
    results.append(False); print(f"FAIL  {type(err).__name__}: {err}")
    print("--- relay.log (last 20 lines) ---\n" + "".join(sc.log().splitlines(True)[-20:]))


# ------------------------------------------------------------------ A: network change, broken proxy, stalled loop
def scenario_a():
    sc = Scenario("a")
    try:
        sc.start_relay([f"127.0.0.1:{sc.port}"])  # peer = itself (same topology as receipt_test)
        sc.start_fakes("sender", "recv")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "proxies did not appear", 25)
        st = sc.status()
        check("A1 advertise was detected from the network and is tracked automatically", st["advertise"] == "10.1.1.1" and st["advertise_auto"] and st["network"] is True, st)

        pids = {n: sc.reg(f"t/{n}")["pid"] for n in ("sender", "recv")}
        sc.set_ip("10.2.2.2")  # Wi-Fi changed
        wait_for(lambda: sc.status()["advertise"] == "10.2.2.2", "new IP not detected", 10)
        wait_for(lambda: all(sc.reg(f"t/{n}") and sc.reg(f"t/{n}")["pid"] != pids[n] for n in pids), "proxies were not rebuilt", 15)
        check("A2 advertise was updated on the IP change and proxies were rebuilt with the new address", True)
        check("A2 the change is in the log", "local address changed: 10.1.1.1 -> 10.2.2.2" in sc.log())

        pids = {n: sc.reg(f"t/{n}")["pid"] for n in pids}
        sc.set_ip("")  # no network
        wait_for(lambda: sc.status()["network"] is False, "network loss not detected", 10)
        time.sleep(3)
        st = sc.status()
        check("A3 on network loss advertise is kept and there is no needless proxy churn",
              st["advertise"] == "10.2.2.2" and all(sc.reg(f"t/{n}") and sc.reg(f"t/{n}")["pid"] == pids[n] for n in pids), st)
        sc.set_ip("10.2.2.2")  # return to the same address
        wait_for(lambda: sc.status()["network"] is True, "network return not detected", 10)
        time.sleep(2)
        check("A4 proxies are not rebuilt when the same IP returns", all(sc.reg(f"t/{n}")["pid"] == pids[n] for n in pids))

        # broken proxy: the process is alive but its record / socket was deleted (e.g. by a cleanup script)
        old = sc.reg("t/sender")["pid"]
        os.unlink(f"{sc.sess}/{old}.json")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/sender")["pid"] != old, "the proxy whose record was deleted was not respawned", 20)
        check("A5 the proxy whose session record was deleted was respawned", "broken (session record deleted)" in sc.log())
        if not relay.IS_WIN:
            r = sc.reg("t/recv"); old = r["pid"]
            os.unlink(r["messagingSocketPath"])
            wait_for(lambda: sc.reg("t/recv") and sc.reg("t/recv")["pid"] != old, "the proxy whose socket was deleted was not respawned", 20)
            check("A6 the proxy whose socket file was deleted was respawned and the new socket responds",
                  relay.ipc_alive(sc.reg("t/recv")["messagingSocketPath"]))

        # stalled monitor loop
        open(sc.hang, "w").close()
        wait_for(lambda: sc.status()["restarts"] >= 1, "the watchdog did not renew the stalled loop", 15)
        time.sleep(2)
        st = sc.status()
        check("A7 the stalled monitor loop was renewed by the watchdog and is running rounds", st["restarts"] >= 1 and st["tick_age"] < 3, st)
        victim = sc.reg("t/sender")["pid"]
        os.unlink(f"{sc.sess}/{victim}.json")
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/sender")["pid"] != victim, "the renewed loop did not repair the proxy", 20)
        check("A8 the renewed loop keeps repairing", True)

        try: relay.http_json("127.0.0.1", sc.port, "wrong", "GET", "/status", timeout=2); denied = False
        except RuntimeError as e: denied = "401" in str(e)
        check("A9 /status requires the shared secret", denied)
    except Exception as e:
        dump(sc, e)
    finally:
        sc.cleanup()


# ------------------------------------------------------------------ B: the peer's address changed
def scenario_b():
    sc = Scenario("b")
    try:
        entry = f"{DEAD}:{sc.port}"  # the address in the config (no longer valid)
        relay.write_json(sc.state, {"peers": {entry: {"label": "t", "ips": []}}})  # from an earlier run: the label is known, no IP
        sc.start_relay([entry])
        sc.start_fakes("sender", "recv")
        wait_for(lambda: sc.status()["peers"][0]["up"] is False, "peer did not show as DOWN", 15)
        check("B1 with an invalid config address the peer is DOWN and the reason is reported", sc.status()["peers"][0]["error"] != "")
        relay.http_json("127.0.0.1", sc.port, SECRET, "GET", "/sessions", ident="t")  # the peer's own polling: announces its identity
        wait_for(lambda: sc.status()["peers"][0]["up"] is True, "could not reach the peer with the learned IP", 30)
        st = sc.status()["peers"][0]
        check("B2 connected using the IP learned from the peer's request (the config address is still invalid)", st["addr"] == "127.0.0.1" and st["label"] == "t", st)
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "proxies were not set up with the learned address", 20)
        check("B3 proxies were set up with the learned address", True)
        saved = relay.read_json(sc.state)["peers"][entry]
        check("B4 the learned IP was written to the state file", "127.0.0.1" in saved["ips"], saved)

        sc.stop_relay()  # the relay restarts (e.g. at login): the config address is still dead, but the IP is remembered
        sc.start_relay([entry])
        wait_for(lambda: sc.status()["peers"][0]["up"] is True, "the remembered IP was not used after the restart", 20)
        check("B5 after the relay restarted it connected right away with the remembered IP", sc.status()["peers"][0]["addr"] == "127.0.0.1")
    except Exception as e:
        dump(sc, e)
    finally:
        sc.cleanup()


# ------------------------------------------------------------------ C: a peer sending broken replies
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
        wait_for(lambda: sc.reg("t/sender") and sc.reg("t/recv"), "the healthy peer's proxies did not appear", 25)
        time.sleep(2)
        st = sc.status()
        junk = next(p for p in st["peers"] if p["label"] == "junk")
        check("C1 incomplete/broken session records are skipped and the healthy peer keeps working", junk["up"] is True and st["tick_age"] < 3 and st["proxies"] == 2, st)
        mode[0] = "no-sessions"
        wait_for(lambda: next(p for p in sc.status()["peers"] if p["entry"].endswith(str(srv.server_address[1])))["up"] is False, "the broken reply was not counted as DOWN", 15)
        time.sleep(2)
        st = sc.status()
        check("C2 a peer with a broken sessions field counts as DOWN; the loop survives and the other peer's proxies stay", st["tick_age"] < 3 and st["proxies"] == 2, st)
        check("C3 broken replies produced no stack trace (Traceback)", "Traceback" not in sc.log())
    except Exception as e:
        dump(sc, e)
    finally:
        srv.shutdown(); sc.cleanup()


# ------------------------------------------------------------------ D: return from sleep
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
        wait_for(lambda: p.up is False, "peer was not polled", 5)
        p.next_try = time.time() + 1000  # we are in a long backoff
        time.sleep(0.6); frozen = p.fails
        time.sleep(0.6)
        check("D1 the peer is not polled while the backoff lasts", p.fails == frozen and r.wakes == 0, (p.fails, frozen))
        jump[0] += 3600  # the machine slept for an hour: the wall clock jumped
        wait_for(lambda: r.wakes == 1, "wake-up not detected", 5)
        wait_for(lambda: p.fails > frozen, "on wake-up the peer was not polled without waiting", 5)
        check("D2 the return from sleep was detected, the backoff was reset and the peer was polled right away", True)
        r.gen += 1  # end the loop
    except Exception as e:
        results.append(False); print(f"FAIL  {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    for fn in (scenario_a, scenario_b, scenario_c, scenario_d): fn()
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
