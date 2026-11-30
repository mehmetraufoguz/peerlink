#!/usr/bin/env python3
"""
peerlink — Claude Code oturumlarını LAN üzerinden birbirine bağlayan relay.

Her makinede bir relay çalışır. Relay, eş makinelerdeki oturumları periyodik olarak sorar
ve her uzak oturum için YEREL bir "proxy oturum" (sahte peer) kaydeder:
    ~/.claude/sessions/<proxy-pid>.json  +  /tmp/cc-socks/<proxy-pid>.sock   (macOS, Linux: Unix socket)
                                         +  \\\\.\\pipe\\LOCAL\\cc-msg-<hex>        (Windows: named pipe)
Böylece uzak oturumlar ListAgents'ta "<etiket>/<isim>" olarak görünür ve SendMessage ile
normal şekilde yazılabilir. Proxy uç noktasına gelen çerçeve HTTP ile karşı relay'e gider;
karşı relay onu gerçek oturumun uç noktasına (socket / pipe) native protokolle teslim eder.
Cevaplar aynı yolu ters yönde izler (from alanı her iki tarafta proxy yoluna yeniden yazılır).
Alıcı Claude'un makbuzları (peer_message_status: tutuldu / reddedildi / süresi doldu / düştü) da öyle: alıcı onları
`from` olarak gördüğü proxy'ye yazar, proxy karşı relay'e iletir, orada asıl göndericiye bırakılır. Alıcı makbuzu
yalnızca mesajı getiren süreçle `from` socket'ini dinleyen süreç aynıysa yazdığından, teslimatı hep o proxy yapar.

Komutlar:
  peerlink up [-d] relay'i başlat (-d: arka planda, log ~/.peerlink.log)
  peerlink down    relay'i durdur;  peerlink restart  config değişince
  peerlink autostart on|off|status   oturum açılışında otomatik başlat (macOS launchd, Linux systemd --user,
                   Windows Başlangıç klasörü)
  peerlink update  git pull + kurulumu yenile + relay'i yeniden başlat
  peerlink setup   etkileşimli eşleştirme: etiket, gizli anahtar, karşı makinenin IP'si; relay'i başlatır
  peerlink peer add|rm|ls  eş makineler;  peerlink label [ad];  peerlink secret [--generate];  peerlink config
                   (config değişince relay çalışıyorsa kendiliğinden yeniden başlar)
  peerlink who     kim var: relay durumu, yerel oturumlar, proxy'ler, eşlerdeki oturumlar  [--host HOST]
  peerlink send    macB/"Oturum adı" "metin"   proxy'siz tek seferlik gönderim (cevap dönmez)
  peerlink doctor  ortamı denetle (python, config, relay, eşler, güvenlik duvarı, ölü proxy'ler)
  peerlink clean   ölü proxy kayıtlarını temizle
  peerlink proxy   (dahili; relay tarafından spawn edilir)

Yapılandırma: ~/.config/peerlink/config.json
  {"secret": "...", "peers": ["192.168.1.20"], "label": "macA", "port": 7437,
   "bind": "0.0.0.0", "advertise": null, "interval": 5}
CLI argümanları dosyayı, PEERLINK_SECRET ortam değişkeni secret alanını geçersiz kılar.

Kendi kendini onarma (restart gerekmesin diye; ayrıntı Relay sınıfının docstring'inde): yerel IP değişimini (Wi-Fi, geç gelen
ağ) izler, eşe ulaşılamazsa hatırlanan/öğrenilen IP'leri dener (~/.config/peerlink/state.json), uykudan dönüşü algılar,
bozuk proxy'leri yeniden doğurur, takılan izleme döngüsünü bekçiyle yeniler. Durum: `peerlink who` / `doctor` / GET /status.

Güvenlik: paylaşılan gizli anahtar (X-Peerlink-Secret başlığı). HTTP düz metin — yalnızca
güvendiğin LAN'da kullan; istersen önüne bir TLS reverse proxy koy.
"""
import argparse, glob, hashlib, http.client, json, os, queue, re, secrets, shutil, signal, socket, subprocess, sys, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "0.8.0"

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# Gerçek Claude Code bu yolları sabit kullanır; ortam değişkenleri yalnızca testlerin gerçek kayıt defterine
# dokunmadan izole çalışması içindir (scripts/receipt_test.py).
SESS_DIR = os.environ.get("PEERLINK_SESS_DIR") or os.path.expanduser("~/.claude/sessions")
SOCK_DIR = os.environ.get("PEERLINK_SOCK_DIR") or "/tmp/cc-socks"  # yalnızca Unix; Windows'ta named pipe adları kullanılır
PROXY_MARK = "peerlinkProxy"
PROXY_DELIVER = "peerlink_deliver"  # relay -> proxy iç çerçevesi: "bu çerçeveyi sen teslim et"
RECEIPT_ACTION = "peer_message_status"
RECEIPT_STATUSES = {"held", "denied", "expired", "delivered", "refused", "dropped"}
SECRET_HEADER = "X-Peerlink-Secret"
LABEL_HEADER = "X-Peerlink-Label"  # isteği atan relay/proxy kendi etiketini bildirir; alıcı onun IP'sini öğrenir
IPV4_RE = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
CONFIG_PATH = os.path.expanduser("~/.config/peerlink/config.json")
STATE_PATH = os.path.join(os.path.dirname(CONFIG_PATH), "state.json")  # hatırlanan eş IP'leri (config'ten ayrı, elle düzenlenmez)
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
    # Claude Code kayıtları UTF-8; Windows'ta open() varsayılanı ANSI kod sayfası olduğundan açıkça belirt
    with open(path, encoding="utf-8-sig") as f:  # -sig: PowerShell 5.1 'Set-Content -Encoding UTF8' BOM yazar
        return json.load(f)


def write_json(path, obj, **kw):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, **kw)


def private_file(path):
    """Dosyayı yalnızca sahibine aç. Windows'ta ~/.claude ve ~/.config zaten kullanıcı profilinde (ACL ile kullanıcıya
    özel), POSIX mod bitleri bir şey yapmaz; yine de hata vermesin."""
    if not IS_WIN:
        os.chmod(path, 0o600)


# ---------------------------------------------------------------- platform layer
# relay.py tek dosya kalmalı (proxy alt süreci bu dosyayı doğrudan çalıştırır, bkz. CLAUDE.md): işletim sistemine bağlı
# her şey bu bölümde toplanır. Geri kalan kod yalnızca şu arayüzleri kullanır:
#   IPC       ipc_endpoint(pid), ipc_listen(path) -> Listener.accept() -> Conn, ipc_connect(path, timeout) -> Conn,
#             peer_pid(conn), ipc_alive(path)       Conn: sendall / recv / settimeout / close
#   Süreç     pid_alive, proc_start, pid_domain, kill_pid, find_relay_pids, detached_popen_kwargs, child_popen_kwargs
#   Servis    SERVICE (Launchd | Systemd | WindowsStartup | None): installed / supervised / active / install / start / stop / remove
# Taşıma: macOS/Linux'ta Unix socket; Windows'ta Claude Code `\\.\pipe\LOCAL\cc-msg-<hex>` named pipe kullanır.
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
    # Yalnızca oluşturan kullanıcı + SYSTEM + yöneticiler; varsayılan DACL "Everyone: okuma" verirdi.
    _PIPE_SDDL = "D:P(A;;GA;;;OW)(A;;GA;;;SY)(A;;GA;;;BA)"

    class _PipeConn:
        """Named pipe ucu; socket benzeri arayüz. recv zaman aşımı PeekNamedPipe yoklamasıyla (overlapped I/O yok)."""

        def __init__(self, h, server=False):
            self.h, self.timeout, self.server, self._peer = h, None, server, None
            p = wintypes.ULONG()  # öbür ucun pid'i: sunucu ucunda istemcininki, istemci ucunda dinleyicininki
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
                    if err in (_ERR_BROKEN_PIPE, _ERR_NOT_CONNECTED): return b""  # karşı taraf kapattı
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
        """Her zaman bir bekleyen pipe örneği tutar (bağlantı gelir gelmez bir sonrakini açar): örnekler arasında istemciler
        ERROR_FILE_NOT_FOUND görmesin. accept ayrı iş parçacığında bloklanır; ana iş parçacığı Ctrl+C alabilsin diye
        kuyruktan zaman aşımıyla okunur."""

        def __init__(self, path):
            self.path, self.q, self.closed = path, queue.Queue(), False
            self._sd, self._sa = ctypes.c_void_p(), None
            if _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(_PIPE_SDDL, 1, ctypes.byref(self._sd), None):
                self._sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), self._sd.value, False)
            self._pending = self._create(first=True)
            threading.Thread(target=self._loop, daemon=True).start()

        def _create(self, first=False):
            # FIRST_PIPE_INSTANCE (0x80000): aynı adı başka bir süreç önceden almışsa başarısız ol
            # PIPE_REJECT_REMOTE_CLIENTS (0x8): pipe ağdan (SMB) erişilemesin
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
                    log("pipe örneği açılamadı:", e); time.sleep(1); self._pending = self._create()
                if ok: self.q.put(_PipeConn(h, server=True))
                else: _k32.CloseHandle(h)

        def accept(self):
            while True:
                if self.closed: raise OSError("listener kapalı")
                try: return self.q.get(timeout=0.5)
                except queue.Empty: pass

        def close(self):
            self.closed = True  # bekleyen örnek daemon iş parçacığıyla süreç sonunda kapanır

    def ipc_endpoint(pid=None):
        return r"\\.\pipe\LOCAL\cc-msg-" + secrets.token_hex(16)  # Claude Code da rastgele 32 hex kullanır

    def ipc_listen(path): return _PipeListener(path)

    def ipc_connect(path, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            h = _k32.CreateFileW(path, 0xC0000000, 0, None, 3, 0, None)  # GENERIC_READ|WRITE, OPEN_EXISTING
            if h not in (None, _INVALID): return _PipeConn(h)
            err = ctypes.get_last_error()
            if err == _ERR_NOT_FOUND: raise FileNotFoundError(f"pipe yok: {path}")
            if err != _ERR_PIPE_BUSY: raise ctypes.WinError(err)
            left = int((deadline - time.monotonic()) * 1000)
            if left <= 0: raise socket.timeout(f"pipe meşgul: {path}")
            _k32.WaitNamedPipeW(path, min(left, 1000))

    def peer_pid(conn): return conn.peer_pid()

    def ipc_alive(path) -> bool:
        return True  # pipe'ın dosyası yok; bağlanarak yoklamak dinleyicinin pipe örneğini tüketirdi, o yüzden yoklanmaz

    def pid_alive(pid: int) -> bool:
        # os.kill(pid, 0) Windows'ta süreci SONLANDIRIR (TerminateProcess); bu yüzden OpenProcess kullan.
        h = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h in (None, _INVALID): return ctypes.get_last_error() == 5  # erişim reddedildi = süreç var
        try:
            code = wintypes.DWORD()
            return bool(_k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            _k32.CloseHandle(h)

    def proc_start(pid: int) -> str:
        """Windows: sürecin oluşturulma zamanı, FILETIME (100 ns) ondalık dizesi. Claude Code registry'sinde de böyle."""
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
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)  # /T: proxy çocukları da

    def find_relay_pids():
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\\.exe$' -and "
              "$_.CommandLine -match '(relay\\.py|-m peerlink).* up' -and $_.ProcessId -ne %d } | "
              "ForEach-Object { $_.ProcessId }" % os.getpid())
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.split()
        return [int(x) for x in out if x.isdigit()]

    _CREATE_NO_WINDOW, _DETACHED, _NEW_GROUP = 0x08000000, 0x00000008, 0x00000200

    def child_popen_kwargs():
        """Relay'in proxy çocukları: pencere açma, çıktı relay'in log'una aksın."""
        kw = {"creationflags": _CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
        try: sys.stdout.fileno(); kw.update(stdout=sys.stdout, stderr=subprocess.STDOUT)
        except (AttributeError, OSError, ValueError): pass
        return kw

    def detached_popen_kwargs():
        """`up -d`: konsoldan ve üst sürecin ömründen bağımsız."""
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
        """Dinleyici hâlâ kabul ediyor mu: socket dosyası silinmemiş (örn. /tmp temizliği) ve bağlanılabiliyor."""
        try: ipc_connect(path, 2).close(); return True
        except OSError: return False

    def peer_pid(conn):
        """Bağlı Unix socket'in öbür ucundaki sürecin pid'i (macOS LOCAL_PEERPID, Linux SO_PEERCRED); alınamazsa None."""
        try:
            if IS_MAC: return struct.unpack("i", conn.getsockopt(0, 2, 4))[0]
            return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, 17, 12))[0]
        except (OSError, struct.error):
            return None

    def pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0); return True
        except PermissionError:
            return True  # başka kullanıcının süreci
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
KEY_START_FIELD = "procStartFt" if IS_WIN else "procStart"  # .key dosyasındaki süreç başlangıcı alanının adı


def same_endpoint(a, b):
    """Uç nokta adlarını karşılaştır (Windows pipe adları büyük/küçük harfe duyarsız)."""
    return (a or "").lower() == (b or "").lower() if IS_WIN else a == b


def install_term_handlers(fn):
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK yalnızca Windows'ta (Ctrl+Break, konsol kapanışı)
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
        sys.exit(f"config okunamadı ({p}): {e}")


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
    """Bir (proxy) oturumun registry + anahtar (+ Unix'te socket) dosyalarını sil. Windows'ta süreç TerminateProcess ile
    sonlandırıldığında kendi temizliğini yapamaz; relay bu yüzden onun yerine siler. Silinen dosya sayısını döner."""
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
    # Windows'ta Claude Code anahtar dosya adını küçük harfe çevrilmiş pipe yolunun sha256'sından üretir (gözlem)
    ident = sock_path.lower() if IS_WIN else sock_path
    return f"{SESS_DIR}/{pid}.{hashlib.sha256(ident.encode()).hexdigest()}.key"


def read_token(pid: int, sock_path: str) -> str:
    return read_json(key_path_for(pid, sock_path))["peerToken"]


def deliver_local(target: dict, frame: dict):
    """Native teslimat: auth satırı + çerçeve, alıcının uç noktasına (Unix socket / named pipe)."""
    token = read_token(target["pid"], target["sock"])
    s = ipc_connect(target["sock"], 5)
    try:
        s.sendall((json.dumps({"type": "auth", "token": token}) + "\n" + json.dumps(frame) + "\n").encode())
        # Alıcı bağlanan sürecin pid'ini (macOS LOCAL_PEERPID, Windows GetNamedPipeClientProcessId) yalnızca bağlantı
        # açıkken okuyabilir; Claude Code'un kendi istemcisi de bu yüzden bağlantıyı 150 ms açık tutar. Kapatırsak pid
        # okunamaz ve alıcının makbuz/cevap doğrulaması bazen yapılır bazen yapılmaz (zamanlamaya bağlı).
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
    # lambda: yerine koyma dizesi regex kaçışı olarak yorumlanmasın (Windows pipe yolunda ters eğik çizgi var: \\.\pipe\...)
    content = re.sub(r'from="uds:[^"]*"', lambda _: f'from="uds:{new_from_path}"', content, count=1)
    content = re.sub(r'from-name="[^"]*"', lambda _: f'from-name="{new_from_name}"', content, count=1)
    return content


class ProxyRefused(Exception):
    pass


def deliver_via_proxy(px: dict, target_pid: int, frame: dict, timeout=8):
    """Çerçeveyi, gönderenin `from` adresini (proxy socket'i) tutan proxy sürecine teslim ettirir.

    Alıcı Claude makbuzu/cevabı `from`'a yazarken, mesajı kendisine getiren bağlantının pid'i ile `from`
    socket'ini dinleyen pid'in aynı olmasını ister (expectPeerPid; uyuşmazsa "wrong-endpoint" ile yazmaz).
    Teslimatı relay süreci yapsa dinleyen proxy ile bağlanan relay farklı pid olur ve makbuzlar reddedilirdi.
    Proxy `{"ok": false}` dönerse ProxyRefused fırlatır (tekrar denenmez); bağlantı/zaman aşımı hatası OSError."""
    token = read_token(px["pid"], px["sock"])
    s = ipc_connect(px["sock"], timeout); s.settimeout(timeout)
    try:
        s.sendall((json.dumps({"type": "auth", "token": token}) + "\n" +
                   json.dumps({"type": PROXY_DELIVER, "target_pid": target_pid, "frame": frame}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk: raise OSError("proxy yanıt vermeden kapandı")
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    finally:
        s.close()
    if not r.get("ok"): raise ProxyRefused(r.get("error", "proxy teslim etmedi"))


def sanitize_receipt(f):
    """Alıcı Claude'un `peer_message_status` çerçevesinden yalnızca bilinen alanları al; başka bir şeyi iletme."""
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
    """ident: bu makinenin etiketi; karşı relay isteğin geldiği IP'yi bu etiketle eşleyip hatırlar (bkz. Relay.learn)."""
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    headers = {SECRET_HEADER: secret, "Content-Type": "application/json"}
    if ident and ident.isascii(): headers[LABEL_HEADER] = ident  # başlıklar latin-1; ASCII dışı etiket gönderilmez
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse(); raw = r.read()
    if r.status >= 300: raise RuntimeError(f"{host}:{port}{path} -> {r.status} {raw[:200]!r}")
    return json.loads(raw or b"{}")


def split_host(h, default_port):
    host, _, port = h.partition(":")
    return host, int(port or default_port)


def detect_local_ip(toward=None):
    """Bu makinenin şu an `toward` adresine (yoksa varsayılan rotaya) çıkış yaptığı IPv4 adresi; ağ yoksa None.
    UDP connect paket yollamaz, yalnızca işletim sisteminden rota seçtirir; ağ değişince sonuç da değişir."""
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
    if sec < 90: return f"{sec} sn"
    if sec < 5400: return f"{sec // 60} dk"
    return f"{sec // 3600} sa {sec % 3600 // 60} dk"


# ---------------------------------------------------------------- proxy (fake peer) process
class FakePeer:
    """Yerel registry'ye sahte bir oturum olarak kaydolur ve socket'ine gelen çerçeveleri verir."""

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
        self.srv.close()  # Unix: socket dosyasını da siler
        for p in (self.key_path, self.reg_path):
            try: os.unlink(p)
            except FileNotFoundError: pass

    def serve(self, handle):
        """Kimliği doğrulanmış her çerçeve için handle(frame, conn) çağır. Her bağlantı kendi iş parçacığında işlenir:
        proxy, kendi HTTP isteğini (forward_user, en çok 15 sn) beklerken relay'in PROXY_DELIVER isteğine de
        bakabilsin; yoksa relay zaman aşımına uğrayıp doğrudan teslime düşer ve proxy sonradan aynı çerçeveyi
        ikinci kez teslim ederdi (alıcı Claude tekrarı "dropped" sayar). conn, bağlantı kapanana dek açıktır;
        relay'in iç çerçevesine yanıt yazmak için kullanılır."""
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
    """Uzak oturum (a.remote_host, a.remote_pid) için yerel sahte peer. Gelen çerçeveleri karşı relay'e iletir."""
    a.secret = a.secret or os.environ.get("PEERLINK_SECRET") or sys.exit("proxy: secret yok (PEERLINK_SECRET)")
    peer = FakePeer(a.name, {"host": a.remote_host, "port": a.remote_port, "remotePid": a.remote_pid,
                             "remoteName": a.remote_name, "label": a.remote_label})
    def bye(*_):
        peer.cleanup()
        if threading.current_thread() is not threading.main_thread(): os._exit(0)  # mirror iş parçacığından: sys.exit süreci bitirmez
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
        """Gerçek alıcı Claude'un makbuzu (peer_message_status: tutuldu/reddedildi/süresi doldu/düştü/bırakıldı)
        bu proxy'nin socket'ine gelir; asıl göndericiye ulaşması için karşı relay'e iletilir."""
        f = sanitize_receipt(frame)
        if f is None:
            log(f"control çerçevesi yok sayıldı: action={frame.get('action')!r} status={frame.get('status')!r}"); return
        body = {"to_pid": a.remote_pid, "frame": f, "origin": origin_of(str(frame.get("from", "")).removeprefix("uds:"))}
        r = http_json(a.remote_host, a.remote_port, a.secret, "POST", "/control", body, timeout=15, ident=a.label)
        log(f"receipt {f['status']} for {f.get('orig_msg_id', '?')[:8]} from '{body['origin']['name']}' -> remote pid {a.remote_pid}: {r}")

    def deliver_for_relay(req, conn):
        """Relay, çerçeveyi bizim üzerimizden teslim ettirir: bağlanan süreç ile `from` socket'ini dinleyen süreç aynı pid olsun."""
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
            else: log(f"bilinmeyen çerçeve türü yok sayıldı: {t!r}")
        except Exception as e:
            log("forward failed:", e)

    peer.serve(handle)


# ---------------------------------------------------------------- relay
class PeerState:
    """Config'teki bir eşin izlenen durumu. Bağlanma sırası: son çalışan adres (yapışkan), config'teki yazım (ad/IP),
    hatırlanan ve eşin kendi isteğinden öğrenilen IP'ler. Böylece mDNS adı çözülemese ya da eşin IP'si değişse de
    eşe bir yoldan ulaşılır."""
    MAX_IPS = 3

    def __init__(self, entry, default_port):
        self.entry = entry
        self.host, self.port = split_host(entry, default_port)
        self.label = None      # eşin etiketi (ilk başarılı yanıttan ya da state dosyasından)
        self.addr = None       # şu an çalışan host; yalnızca o çalışmayı bırakınca başkasına geçilir
        self.ips = []          # bilinen IPv4'ler, en yeni önde
        self.up = None         # None: henüz denenmedi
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
    """Relay, kendi kendini izler ve onarır (`peerlink restart` gerektiren durumlar kendiliğinden düzelsin diye):
      - yerel IP değişince (Wi-Fi değişti, ağ geç geldi) advertise güncellenir, proxy'ler yeniden kurulur;
      - eşe ulaşılamazsa hatırlanan/öğrenilen IP'lerle denenir; çalışan adres değişince proxy'ler taşınır;
      - uykudan/askıdan dönüş algılanır, eşler beklemeden yeniden yoklanır;
      - socket'i ya da kaydı silinmiş / yanıt vermeyen proxy'ler yeniden doğurulur;
      - izleme döngüsü hata verse de ölmez, takılırsa bekçi (watchdog) yenisini başlatır."""
    PROXY_GRACE = 10.0    # yeni proxy'nin socket'ini açması için tanınan süre (sn)
    WATCH_EVERY = 15.0    # bekçi kaç sn'de bir bakar
    STALL_LIMIT = None    # döngü bu kadar sn ilerlemezse takılmış sayılır (None: max(90, 20 x interval))

    def __init__(self, a):
        self.a = a
        self.proxies = {}       # (etiket, uzak pid) -> Popen
        self.proxy_info = {}    # aynı anahtar -> {"t": doğum zamanı, "bad": art arda başarısız denetim}
        self.lock = threading.Lock()
        pinned = getattr(a, "advertise_pinned", None)
        self.pinned = bool(getattr(a, "advertise", None)) if pinned is None else pinned  # elle verilen adres izlenmez
        self.peers = [PeerState(h, a.port) for h in a.peer]
        self.unclaimed = {}     # etiketi henüz bilinmeyen eşlerden gelen isteklerden öğrenilen {etiket: ip}
        self.state_path = getattr(a, "state_path", None)
        self.saved = None
        self.net_up = None      # None: henüz bakılmadı, True/False: yerel adres var/yok
        self.clock = time.time  # duvar saati (uyku/askı algılamak için); testler değiştirebilir
        self.started = time.time()
        self.beat = time.monotonic()
        self.gen = 0            # izleme döngüsü kuşağı: bekçi yenisini başlatınca eskisi kendiliğinden çıkar
        self.wakes = 0
        self.restarts = 0
        self.load_state()

    @staticmethod
    def proxy_name(label, remote_name):
        return f"{label}/{remote_name}"

    # ------------------------------------------------ kalıcı durum (eşlerin etiketi ve bilinen IP'leri)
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
            log("state yazılamadı:", e)

    def learn(self, label, ip):
        """Gizli anahtarı bilen bir eşin istek attığı adresi öğren: eşin IP'si değiştiyse ve config'teki adres artık
        geçersizse (DHCP, ağ değişimi) eşe bu adresten ulaşılır. Eşin kendi yoklaması çalıştığı sürece yön tek olsa da yeter."""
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

    # ------------------------------------------------ proxy yaşam döngüsü
    def ensure_proxy(self, host, port, remote_pid, remote_name, label):
        # Anahtar (etiket, uzak pid): aynı eşe farklı adreslerle (IP, hostname, loopback) ulaşılsa da tek proxy.
        key = (label, remote_pid)
        with self.lock:
            p = self.proxies.get(key)
            if p and p.poll() is None: return
            cmd = [sys.executable, os.path.abspath(__file__), "proxy", "--name", self.proxy_name(label, remote_name),
                   "--remote-host", host, "--remote-port", str(port), "--remote-pid", str(remote_pid),
                   "--remote-name", remote_name, "--remote-label", label,
                   "--local-host", self.a.advertise, "--local-port", str(self.a.port), "--label", self.a.label,
                   "--interval", str(self.a.interval)]
            # secret komut satırına değil ortam değişkenine (ps'te görünmesin)
            self.proxies[key] = subprocess.Popen(cmd, env={**os.environ, "PEERLINK_SECRET": self.a.secret,
                                                           "PYTHONIOENCODING": "utf-8"}, **child_popen_kwargs())
            self.proxy_info[key] = {"t": time.time(), "bad": 0}
            log(f"spawned proxy for {label}/{remote_name} (remote pid {remote_pid})")

    @staticmethod
    def stop_proxy(p):
        """Proxy sürecini durdur ve kayıt dosyalarını sil (Windows'ta terminate sert sonlandırmadır, proxy kendi temizliğini yapamaz)."""
        p.terminate()
        try: p.wait(timeout=3)
        except subprocess.TimeoutExpired: p.kill()
        remove_session_files(p.pid)

    def drop_proxy(self, key):
        """Kilit altında çağrılır."""
        p = self.proxies.pop(key, None)
        self.proxy_info.pop(key, None)
        if p: self.stop_proxy(p)

    def stop_all_proxies(self):
        with self.lock:
            for key in list(self.proxies): self.drop_proxy(key)

    def recycle(self, why, label=None):
        """Proxy'leri (yalnızca `label` eşinin olanları ya da hepsini) durdur; bir sonraki yoklama güncel bilgiyle yeniden doğurur."""
        with self.lock:
            keys = [k for k in self.proxies if label is None or k[0] == label]
            for k in keys: self.drop_proxy(k)
        if keys: log(f"{len(keys)} proxy yeniden kuruluyor ({why})")

    def proxy_sock_for(self, label, remote_pid):
        for s in local_sessions(include_proxies=True):
            pr = s.get("proxy")
            if pr and pr.get("label") == label and pr.get("remotePid") == remote_pid:
                return s
        return None

    @staticmethod
    def proxy_fault(pid):
        """Proxy süreci yaşıyor ama uç noktası bozuksa nedenini döndür (kayıt/anahtar/socket silinmiş, dinleyici yanıtsız)."""
        try: sock = read_json(f"{SESS_DIR}/{pid}.json").get("messagingSocketPath")
        except FileNotFoundError: return "oturum kaydı silinmiş"
        except Exception as e: return f"oturum kaydı okunamıyor ({e.__class__.__name__})"
        if not sock: return None
        if not os.path.exists(key_path_for(pid, sock)): return "anahtar dosyası silinmiş"
        if not ipc_alive(sock): return "uç nokta yanıt vermiyor"
        return None

    def verify_proxies(self):
        now = time.time()
        with self.lock: items = list(self.proxies.items())
        for key, p in items:
            info = self.proxy_info.get(key)
            if p.poll() is not None or not info or now - info["t"] < self.PROXY_GRACE: continue  # ölü olanı ensure_proxy doğurur
            why = self.proxy_fault(p.pid)
            info["bad"] = info["bad"] + 1 if why else 0
            if info["bad"] >= 2:  # tek seferlik okuma hatasına (yarım yazılmış kayıt) güvenme
                log(f"proxy {key[0]}/{key[1]} bozuk ({why}); yeniden kuruluyor")
                with self.lock:
                    if self.proxies.get(key) is p: self.drop_proxy(key)

    # ------------------------------------------------ ağ ve eş izleme
    def check_network(self):
        """Yerel IP'yi izle (elle `advertise` verilmediyse). Ağ geç gelirse ya da değişirse proxy'ler yeni adresle yeniden kurulur."""
        if self.pinned: return
        toward = next((p.addr for p in self.peers if p.up and p.addr), None)
        ip = detect_local_ip(toward)
        if ip is None:
            if self.net_up is not False: log("ağ yok (yerel adres bulunamadı); ağ gelince kendiliğinden devam edilecek")
            self.net_up = False
            return
        if self.net_up is False: log(f"ağ geri geldi: {ip}")
        self.net_up = True
        if ip != self.a.advertise:
            log(f"yerel adres değişti: {self.a.advertise} -> {ip}")
            self.a.advertise = ip
            self.recycle("yerel adres değişti")

    def poll_peer(self, p):
        if time.time() < p.next_try: return
        extra = [ip for lbl, ip in self.unclaimed.items() if p.label is None and not any(q.label == lbl for q in self.peers)]
        err = None
        for addr in p.candidates(extra)[:4]:
            try:
                r = http_json(addr, p.port, self.a.secret, "GET", "/sessions", timeout=3, ident=self.a.label)
                if not isinstance(r.get("sessions"), list): raise ValueError("beklenmeyen yanıt")
                break
            except Exception as e:
                err = e
        else:
            return self.peer_down(p, err)
        self.peer_up(p, addr, r)

    def peer_down(self, p, err):
        now = time.time()
        msg = (str(err) or err.__class__.__name__) if err else "adres yok"
        who = f"{p.entry}" + (f" ({p.label})" if p.label else "")
        if p.up is not False:
            log(f"peer {who} erişilemiyor: {msg}"); p.since = now; p.last_note = now
        elif now - p.last_note > 600:
            log(f"peer {who} {fmt_dur(now - p.since)} süredir erişilemiyor: {msg}"); p.last_note = now
        p.up = False; p.fails += 1; p.err = msg
        p.next_try = now + min(self.a.interval * 2 ** min(p.fails - 1, 3), max(15.0, self.a.interval))  # 1,2,4,8 x interval; en çok ~15 sn

    def peer_up(self, p, addr, r):
        now = time.time()
        label = r.get("label") or p.host
        if p.up is False: log(f"peer {p.entry} ({label}) tekrar erişilebilir: {addr} ({fmt_dur(now - p.since)} sonra)")
        elif p.up is None: log(f"peer {p.entry} ({label}) erişilebilir: {addr}")
        if p.up is not True: p.since = now
        if p.label and label != p.label:
            log(f"uyarı: peer {p.entry} etiketi değişti: {p.label} -> {label} (adres başka bir makineye geçmiş olabilir)")
        if p.addr and addr != p.addr:
            log(f"peer {label}: çalışan adres {p.addr} -> {addr}")
            self.recycle(f"{label} adresi değişti", label=label)
        went_up = p.up is not True
        p.label, p.addr, p.up, p.fails, p.err, p.next_try = label, addr, True, 0, "", 0.0
        self.unclaimed.pop(label, None)
        if not IPV4_RE.fullmatch(addr) and (went_up or not p.ips or now - p.ip_checked > 300):
            p.ip_checked = now  # ad çözümü bu turda başarılı oldu; çözülen IP'yi, ad bir gün çözülmezse diye sakla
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
            except Exception as e:  # tek bir eşin bozuk yanıtı öbürlerinin ve döngünün ölmesine yol açmasın
                log(f"peer {p.entry} yoklaması hata verdi: {e.__class__.__name__}: {e}")

    def on_wake(self, gap):
        self.wakes += 1
        log(f"uyku/askıdan dönüş algılandı (~{fmt_dur(gap)}); eşler hemen yeniden yoklanıyor")
        for p in self.peers: p.next_try = 0.0

    def reconcile(self, gen=None):
        """İzleme döngüsü. Uykuda monotonic saat durur ama duvar saati ilerler; bir `interval` uykusundan beklenenden
        çok geç dönmek, makinenin uyuduğu (ya da sürecin askıya alındığı) demektir."""
        gen = self.gen if gen is None else gen
        while gen == self.gen:
            try: self.tick()
            except Exception as e:
                log(f"izleme turu hata verdi, sürüyor: {e.__class__.__name__}: {e}")
            self.beat = time.monotonic()
            t0 = self.clock()
            time.sleep(self.a.interval)
            gap = self.clock() - t0 - self.a.interval
            if gap > max(20.0, self.a.interval * 3): self.on_wake(gap)

    def watchdog(self):
        """İzleme döngüsü takılırsa (örn. cevap vermeyen ad çözümü) yenisini başlat; eski, uyandığında kuşağı geçmiş görüp çıkar."""
        limit = self.STALL_LIMIT or max(90.0, self.a.interval * 20)
        while True:
            time.sleep(self.WATCH_EVERY)
            stalled = time.monotonic() - self.beat
            if stalled > limit:
                self.restarts += 1
                log(f"izleme döngüsü {fmt_dur(stalled)} süredir ilerlemiyor; yeniden başlatılıyor")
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

    # ------------------------------------------------ teslimat
    def reply_origin(self, o, observed=None):
        """Uzak göndericinin yerel temsilcisi: (from yolu, from adı, proxy oturumu | None). Alıcı Claude cevabı ve
        makbuzu bu yola yazar; proxy yoksa (henüz doğmadı) cevap yolu olmayan sahte bir yol kullanılır.
        Proxy gerekiyorsa eşe bilinen çalışan adresle, yoksa göndericinin bildirdiği adresle (loopback/boşsa isteğin
        geldiği adresle) bağlanılır."""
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
        """Çerçeveyi alıcı oturuma ilet. Mümkünse `from` socket'ini tutan proxy süreci bağlansın (bkz. deliver_via_proxy);
        proxy'ye ulaşılamazsa doğrudan teslim edilir (mesaj gider, ama alıcının makbuzları reddedilebilir)."""
        if px:
            try:
                return deliver_via_proxy(px, target["pid"], frame)
            except ProxyRefused:
                raise
            except Exception as e:
                log(f"proxy üzerinden teslim edilemedi ({e}); doğrudan teslim ediliyor, makbuzlar ulaşmayabilir")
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
        """Uzak alıcının makbuzunu (peer_message_status) yerel göndericiye ilet; orig_msg_id relay boyunca
        korunduğu için Claude makbuzu kendi gönderdiği mesajla eşleştirir."""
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
                    # Sinyalsiz, her platformda zarif durdurma (Windows'ta SIGTERM yok). Yalnızca yerel makineden.
                    if not self._from_loopback(): return self._json(403, {"error": "yalnızca yerel"})
                    self._json(200, {"ok": True})
                    return threading.Thread(target=srv.shutdown, daemon=True).start()
                if self.path in ("/deliver", "/control"):
                    try: return self._json(200, (relay.deliver if self.path == "/deliver" else relay.control)(body, self.client_address[0]))
                    except Exception as e: return self._json(500, {"ok": False, "error": str(e)})
                self._json(404, {"error": "not found"})

        srv = ThreadingHTTPServer((self.a.bind, self.a.port), H)
        log(f"relay '{self.a.label}' v{__version__} listening on {self.a.bind}:{self.a.port}, "
            f"advertise={self.a.advertise}{'' if self.pinned else ' (otomatik izleniyor)'}, peers={self.a.peer}")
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
    return resolve(a, cfg, "secret", env="PEERLINK_SECRET") or sys.exit("secret gerekli (--secret / config / PEERLINK_SECRET)")


def peer_list(a, cfg):
    return resolve(a, cfg, "peer", []) or cfg.get("peers", [])


def print_sessions(sessions, indent="  "):
    for s in sessions:
        print(f"{indent}{s['pid']:>6}  {s['status'] or '-':<6} {s['name']}")


def relay_status(port, secret):
    """Çalışan relay'in kendi izleme durumu (Relay.status); eski sürüm /status bilmez ya da secret yanlışsa None."""
    try: return http_json("127.0.0.1", port, secret or "", "GET", "/status", timeout=2)
    except Exception: return None


def peer_line(p):
    if p["up"]: return f"{p['entry']}  UP  label={p['label']} adres={p['addr']} ({fmt_dur(p['since'])} süredir)"
    if p["up"] is False: return f"{p['entry']}  DOWN {fmt_dur(p['since'])} süredir; relay kendiliğinden deniyor: {p['error']}"
    return f"{p['entry']}  henüz denenmedi"


def cmd_who(a, cfg):
    """Kim var? Yerel relay, yerel oturumlar, proxy'ler ve eşlerdeki oturumlar."""
    port = resolve(a, cfg, "port", DEFAULT_PORT)
    secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET")
    if a.host:  # yalnızca uzak makine
        h, prt = split_host(a.host, port)
        r = http_json(h, prt, secret or sys.exit("secret gerekli"), "GET", "/sessions")
        print(f"{r.get('label')} ({h}:{prt}):"); print_sessions(r["sessions"]); return
    try:
        h = http_json("127.0.0.1", port, "", "GET", "/health", timeout=2)
        print(f"relay: UP  label={h['label']} v{h['version']} peers={h['peers']} proxies={h['proxies']}")
        st = relay_status(port, secret)
        if st:
            net = {True: "var", False: "YOK", None: "?"}[st["network"]]
            print(f"       adres={st['advertise']}{' (otomatik izleniyor)' if st['advertise_auto'] else ''}  ağ={net}  "
                  f"uyanış={st['wakes']}  onarım={st['restarts']}")
            for pr in st["peers"]: print(f"       {peer_line(pr)}")
    except Exception as e:
        print(f"relay: DOWN on 127.0.0.1:{port} ({e.__class__.__name__})  -> 'peerlink up' ile başlat")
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
    """'label/isim' veya --host + isim -> (host, port, relay_sessions, hedef)."""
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
            sys.exit(f"'{label}' etiketli eş bulunamadı. Eşler: {peer_list(a, cfg) or '(config yok)'}")
    else:
        sys.exit("hedefi 'etiket/oturum adı' olarak ver ya da --host kullan")
    t = find_session(r["sessions"], name)
    if not t: sys.exit(f"'{name}' için tek eşleşme yok. Oturumlar: {[s['name'] for s in r['sessions']]}")
    return h, prt, secret, t


def cmd_send(a, cfg):
    """Proxy'siz tek seferlik gönderim (cevap yolu yoktur)."""
    h, prt, secret, t = resolve_target(a, cfg)
    label = resolve(a, cfg, "label", HOSTNAME)
    content = wrap_content(a.text, NOREPLY_PATH, f"{label}/cli")
    body = {"to_pid": t["pid"], "content": content,
            "origin": {"host": "", "port": 0, "pid": None, "name": "cli", "label": label}}
    r = http_json(h, prt, secret, "POST", "/deliver", body)
    print(f"-> {t['name']} @ {h}:{prt}: {'ok' if r.get('ok') else r}")


def cmd_doctor(a, cfg):
    """Ortamı denetle; her satır ok/warn/FAIL ile başlar, sonda sonraki adım önerilir. Çıkış kodu: FAIL varsa 1."""
    fails, warns, hints = [], [], []
    def ok(m, _hint=None): print(f"  ok    {m}")
    def warn(m, hint=None): warns.append(m); print(f"  warn  {m}"); hint and hints.append(hint)
    def fail(m, hint=None): fails.append(m); print(f"  FAIL  {m}"); hint and hints.append(hint)

    print("peerlink doctor")
    v = sys.version_info
    (ok if v >= (3, 9) else fail)(f"python {v.major}.{v.minor}" + ("" if v >= (3, 9) else " (3.9+ gerekli)"))
    try:
        claude = shutil.which("claude") or "claude"  # Windows'ta claude.cmd/.exe'yi which çözer
        cv = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=5).stdout.strip().split()[0]
        (ok if cv == CLAUDE_VERSION_TESTED else warn)(f"claude {cv}" + ("" if cv == CLAUDE_VERSION_TESTED else f" (test edilen {CLAUDE_VERSION_TESTED}; proxy'ler ListAgents'ta görünmezse protokol değişmiş olabilir)"))
    except Exception:
        if IS_WIN: ok("claude CLI PATH'te değil (Claude Desktop kullanıyor olabilirsin; oturum kayıtları ~/.claude/sessions'ta)")
        else: warn("claude CLI bulunamadı (PATH'te değil?)")
    if not shutil.which("peerlink"):
        bindir = os.path.expanduser("~/.local/bin")
        warn("'peerlink' PATH'te yok",
             f"python -m peerlink ... ya da install.ps1'i yeniden çalıştır ({bindir} PATH'e eklenir)" if IS_WIN else
             f"export PATH=\"{bindir}:$PATH\"  (veya python3 -m peerlink / python3 ~/.peerlink/peerlink/relay.py kullan)")
    else:
        ok("peerlink PATH'te")

    port = resolve(a, cfg, "port", DEFAULT_PORT)
    secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET")
    peers = peer_list(a, cfg)
    label = resolve(a, cfg, "label", HOSTNAME)
    if not os.path.exists(CONFIG_PATH):
        fail(f"config yok: {CONFIG_PATH}", "peerlink setup   (kullanıcı kendisi çalıştırsın; anahtar sohbete yazılmasın)")
    else:
        ok(f"config: {CONFIG_PATH}")
        if not secret: fail("config'te secret yok", "peerlink setup")
        elif secret.startswith("DEGISTIR"): fail("config'teki secret örnek değer", "peerlink setup")
        if not peers: fail("config'te peers boş", "peerlink peer add <karşı makinenin IP'si>   (ya da: peerlink setup)")
        if label == HOSTNAME and not cfg.get("label"): warn(f"label verilmedi, hostname kullanılacak: {HOSTNAME}")

    if IS_WIN:
        (ok if os.path.isdir(SESS_DIR) else warn)(f"oturum kayıtları: {SESS_DIR}" + ("" if os.path.isdir(SESS_DIR) else " yok: bu makinede hiç Claude Code oturumu çalışmıyor"))
    elif os.path.isdir(SOCK_DIR):
        st = os.stat(SOCK_DIR)
        (ok if st.st_uid == os.getuid() and (st.st_mode & 0o077) == 0 else fail)(f"{SOCK_DIR} (uid={st.st_uid}, mode={oct(st.st_mode & 0o777)})")
    else:
        warn(f"{SOCK_DIR} yok: bu makinede hiç Claude Code oturumu çalışmıyor")
    sess = local_sessions(include_proxies=True)
    real = [s for s in sess if not s["proxy"]]; prox = [s for s in sess if s["proxy"]]
    (ok if real else warn)(f"yerel oturum: {len(real)}" + ("" if real else " (uzak taraf sana yazamaz, sen yazabilirsin)"))
    stale = 0
    for p in glob.glob(f"{SESS_DIR}/*.json"):
        try: r = read_json(p)
        except Exception: continue
        if r.get(PROXY_MARK) and not pid_alive(int(r.get("pid", 0))): stale += 1
    (warn if stale else ok)(f"ölü proxy kaydı: {stale}", "peerlink clean" if stale else None)

    relay_up = False
    try:
        h = http_json("127.0.0.1", port, "", "GET", "/health", timeout=2); relay_up = True
        ok(f"relay UP: label={h['label']} v{h['version']} proxies={h['proxies']}")
        if h["label"] != label: warn(f"çalışan relay'in etiketi ({h['label']}) config'ten ({label}) farklı; eski config ile başlatılmış")
    except Exception as e:
        fail(f"relay DOWN (127.0.0.1:{port}: {e.__class__.__name__})", "peerlink up -d")
    st = relay_status(port, secret) if relay_up else None
    if st:  # relay kendi kendini izler; burada yalnızca gördüğünü göster (uyarılar geçici olabilir, kendiliğinden düzelir)
        net_ok = st["network"] is not False
        (ok if net_ok else warn)(f"relay'in gördüğü yerel adres: {st['advertise']}" + (" (otomatik izleniyor)" if st["advertise_auto"] else " (config'te sabit)")
                                 + ("" if net_ok else "; ağ yok, gelince kendiliğinden devam eder"))
        (ok if st["tick_age"] < 60 else warn)(f"relay izleme döngüsü canlı (son tur {st['tick_age']:.0f} sn önce)")
        for pr in st["peers"]: (ok if pr["up"] else warn)(f"relay'in eş görüşü: {peer_line(pr)}")
    ok(f"proxy oturum: {len(prox)}") if prox else (warn("hiç proxy yok: eşler erişilemiyor ya da orada oturum yok") if relay_up else None)
    if SERVICE:
        if autostart_enabled():
            if SERVICE.supervised and not supervised_active():
                warn(f"autostart açık ({SERVICE.kind}), ama servis yüklü değil", "peerlink up -d")
            else:
                ok(f"autostart açık ({SERVICE.kind})")
        else:
            warn("autostart kapalı: makine yeniden başlayınca relay başlamaz", "peerlink autostart on")
    if IS_WIN:
        rule = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=peerlink"], capture_output=True).returncode == 0
        if rule: ok("güvenlik duvarı: 'peerlink' gelen kuralı var")
        else: warn(f"güvenlik duvarı: 'peerlink' kuralı yok; diğer makineler TCP {port}'e ulaşamayabilir",
                   f"yönetici PowerShell: New-NetFirewallRule -DisplayName peerlink -Direction Inbound -Protocol TCP -LocalPort {port} -Action Allow -Profile Private")

    for pth in peers:
        h, prt = split_host(pth, port)
        try:
            r = http_json(h, prt, secret or "", "GET", "/sessions", timeout=3)
            if r.get("label") == label: fail(f"eş {h}:{prt} etiketi seninle aynı ({label}); etiketler makine başına benzersiz olmalı", "--label farklı bir ad")
            else: ok(f"eş {h}:{prt} UP label={r['label']} oturum={len(r['sessions'])}")
        except RuntimeError as e:
            if "401" in str(e): fail(f"eş {h}:{prt} 401: gizli anahtar uyuşmuyor", "iki makinede aynı secret olmalı")
            else: fail(f"eş {h}:{prt} hata: {e}")
        except socket.timeout:
            fail(f"eş {h}:{prt} zaman aşımı: IP yanlış, makine kapalı ya da güvenlik duvarı {prt} portunu kesiyor", "karşı makinede: peerlink doctor; macOS güvenlik duvarında python3'e gelen bağlantı izni")
        except ConnectionRefusedError:
            fail(f"eş {h}:{prt} bağlantı reddedildi: makine açık ama relay çalışmıyor", "karşı makinede: peerlink up")
        except OSError as e:
            if e.errno in (65, 51, 113, 101, 10065, 10051):  # EHOSTUNREACH / ENETUNREACH (macOS, Linux, Windows WSA)
                fail(f"eş {h}:{prt} ağda yok (no route to host): IP yanlış ya da makine bu ağda değil",
                     "karşı makinede IP'yi doğrula: ipconfig getifaddr en0 (macOS) / hostname -I (Linux) / ipconfig (Windows); sonra config'teki peers'ı düzelt")
            else:
                fail(f"eş {h}:{prt} {e.__class__.__name__}: {e}")
        except Exception as e:
            fail(f"eş {h}:{prt} {e.__class__.__name__}: {e}")

    print()
    if hints:
        print("sonraki adım:"); [print(f"  - {x}") for x in dict.fromkeys(hints)]
    print(f"{'SORUN VAR' if fails else 'HAZIR'}: {len(fails)} hata, {len(warns)} uyarı")
    sys.exit(1 if fails else 0)


# ---------------------------------------------------------------- config komutları
def save_config(cfg, path=None):
    path = path or CONFIG_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f: json.dump(cfg, f, indent=2, ensure_ascii=False); f.write("\n")
    private_file(path)


def restart_if_running(a, cfg, why):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if relay_health(port) or supervised_active():
        print(f"relay yeniden başlatılıyor ({why})...")
        cmd_restart(a, cfg)
    else:
        print("relay çalışmıyor; başlatmak için: peerlink up -d")


def cmd_peer(a, cfg):
    peers = list(cfg.get("peers", []))
    if a.action == "ls":
        if not peers: print("eş yok. ekle: peerlink peer add <host>[:port]"); return
        port = resolve(a, cfg, "port", DEFAULT_PORT); secret = resolve(a, cfg, "secret", env="PEERLINK_SECRET") or ""
        for pth in peers:
            h, prt = split_host(pth, port)
            try:
                r = http_json(h, prt, secret, "GET", "/sessions", timeout=3)
                print(f"  {pth:<32} UP    label={r['label']}  oturum={len(r['sessions'])}")
            except RuntimeError as e:
                print(f"  {pth:<32} 401   gizli anahtar uyuşmuyor" if "401" in str(e) else f"  {pth:<32} HATA  {e}")
            except Exception as e:
                print(f"  {pth:<32} DOWN  {e.__class__.__name__}")
        return
    if not a.hosts: sys.exit("en az bir host ver: peerlink peer add <host>[:port]")
    if a.action == "add":
        new = [h for h in a.hosts if h not in peers]
        if not new: print("zaten listede:", ", ".join(a.hosts)); return
        cfg["peers"] = peers + new; save_config(cfg, a.config)
        print("eklendi:", ", ".join(new), "| peers =", cfg["peers"])
    elif a.action == "rm":
        gone = [h for h in a.hosts if h in peers]
        if not gone: sys.exit(f"listede yok: {', '.join(a.hosts)} | peers = {peers}")
        cfg["peers"] = [h for h in peers if h not in gone]; save_config(cfg, a.config)
        print("silindi:", ", ".join(gone), "| peers =", cfg["peers"])
    restart_if_running(a, cfg, "eş listesi değişti")


def cmd_label(a, cfg):
    if not a.name:
        print(f"label: {cfg.get('label') or HOSTNAME + ' (varsayılan: hostname)'}"); return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", a.name):
        sys.exit("etiket: harf/rakamla başlasın, en çok 32 karakter, yalnızca harf rakam . _ -")
    cfg["label"] = a.name; save_config(cfg, a.config)
    print(f"label = {a.name}  (uzak makinelerde oturumların '{a.name}/<ad>' olarak görünür)")
    restart_if_running(a, cfg, "etiket değişti")


def cmd_secret(a, cfg):
    import getpass
    if a.generate:
        val = secrets.token_hex(24); print(val); print("(bu anahtarı diğer makinelerde de aynen kullan)", file=sys.stderr)
    elif not sys.stdin.isatty():
        val = sys.stdin.readline().strip()
    else:
        val = getpass.getpass("gizli anahtar (yazarken görünmez): ")
    if len(val) < 16: sys.exit("anahtar en az 16 karakter olsun (öneri: peerlink secret --generate)")
    cfg["secret"] = val; save_config(cfg, a.config)
    print(f"secret kaydedildi ({len(val)} karakter) -> {a.config or CONFIG_PATH}")
    restart_if_running(a, cfg, "anahtar değişti")


def _ask(prompt, default=""):
    s = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return s or default


def _yes(prompt, default=True):
    s = input(f"{prompt} [{'E/h' if default else 'e/H'}]: ").strip().lower()
    return default if not s else s in ("e", "evet", "y", "yes")


def cmd_setup(a, cfg):
    try:
        _setup(a, cfg)
    except (EOFError, KeyboardInterrupt):
        sys.exit("\niptal edildi (girdi alınamadı). Terminalde çalıştır: peerlink setup")


def _setup(a, cfg):
    """Etkileşimli eşleştirme: etiket, gizli anahtar ve karşı makinelerin IP'sini sorar, config'i yazar, relay'i
    (isteğe bağlı oturum açılışında otomatik) başlatır ve doctor çalıştırır. Bayraklarla (--label/--secret/--peer)
    sorular atlanır; kurulum betiği (install.sh / install.ps1) bu komutu çalıştırmaz, kullanıcı ayrıca çalıştırır."""
    import getpass
    interactive = sys.stdin is not None and sys.stdin.isatty()
    print("peerlink eşleştirme: bu makineyi diğer makinelerle bağlar (config: %s)\n" % (a.config or CONFIG_PATH))

    # 1) etiket
    label = a.label
    if not label:
        default = cfg.get("label") or HOSTNAME
        label = _ask("1/3  Bu makinenin adı (diğer makinelerde 'ad/oturum' olarak görünür)", default) if interactive else default
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", label):
        sys.exit("etiket: harf/rakamla başlasın, en çok 32 karakter, yalnızca harf rakam . _ -")

    # 2) gizli anahtar
    have = cfg.get("secret") if cfg.get("secret") and not str(cfg["secret"]).startswith("DEGISTIR") else None
    if a.secret:
        secret = a.secret
    elif have and (not interactive or _yes("2/3  Kayıtlı gizli anahtar korunsun mu?", True)):
        secret = have; print("     mevcut gizli anahtar korundu")
    elif interactive:
        print("2/3  Gizli anahtar: tüm makinelerde AYNI olmalı. İlk makinede boş bırak, yeni üretilir; diğerlerinde ilkindekini gir.")
        secret = getpass.getpass("     anahtar (yazarken görünmez): ").strip()
        if not secret:
            secret = secrets.token_hex(24)
            print(f"     yeni anahtar üretildi; diğer makinelerde bunu gir: {secret}")
    else:
        sys.exit("gizli anahtar yok: terminalde çalıştır ya da --secret ver")
    if len(secret) < 16: sys.exit("anahtar en az 16 karakter olsun")

    # 3) eşler
    peers = list(a.peer)
    if not peers:
        current = list(cfg.get("peers", []))
        if interactive:
            raw = _ask("3/3  Bağlanılacak makinenin IP'si (birden fazlaysa virgülle ayır)", ", ".join(current))
            peers = [x for x in re.split(r"[,\s;]+", raw) if x]
        else:
            peers = current
    if not peers: print("     uyarı: hiç eş girilmedi; sonradan eklemek için: peerlink peer add <IP>")

    cfg = {**cfg, "label": label, "secret": secret, "peers": peers}
    cfg.setdefault("port", DEFAULT_PORT); cfg.setdefault("bind", "0.0.0.0"); cfg.setdefault("advertise", None); cfg.setdefault("interval", 5)
    save_config(cfg, a.config)
    print(f"\nkaydedildi: label={label}, peers={peers or '(yok)'}, secret=({len(secret)} karakter)")
    if a.no_start: return

    # 4) başlat
    print("\nrelay başlatılıyor...")
    a.daemon = True; cmd_restart(a, cfg)
    if SERVICE and not autostart_enabled() and (a.autostart or (interactive and _yes("\nOturum açılışında otomatik başlasın mı?", True))):
        a.action = "on"; cmd_autostart(a, cfg)
    print()
    cmd_doctor(a, cfg)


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


# ---------------------------------------------------------------- servis: oturum açılışında otomatik başlatma
# Arayüz (platform katmanındaki SERVICE): kind, supervised (süreci denetleyip çökünce yeniden başlatır mı),
# installed(), active() (denetleyiciye yüklü mü), install(), start(port), stop(), remove(), describe().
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
    """Servis için relay.py yolu. Repo macOS gizlilik korumalı bir klasördeyse (Documents/Desktop/Downloads)
    launchd oradan okuyamaz; ~/.peerlink altında bir çalışma kopyası oluşturup onu kullan."""
    rel = os.path.relpath(REPO_DIR, os.path.expanduser("~"))
    if not IS_MAC or rel.split(os.sep)[0] not in TCC_DIRS:
        return os.path.abspath(__file__)
    if not os.path.isdir(os.path.join(RUNTIME_DIR, ".git")):
        log(f"repo gizlilik korumalı klasörde ({rel}); launchd için {RUNTIME_DIR} klonlanıyor")
        r = subprocess.run(["git", "clone", "-q", REPO_DIR, RUNTIME_DIR], capture_output=True, text=True)
        if r.returncode != 0: sys.exit(f"klon başarısız: {r.stderr.strip()}")
    else:
        subprocess.run(["git", "-C", RUNTIME_DIR, "pull", "-q", "--ff-only"], capture_output=True)
    return os.path.join(RUNTIME_DIR, "peerlink", "relay.py")


class Launchd:
    """macOS: ~/Library/LaunchAgents plist'i; KeepAlive ile çökerse yeniden başlar."""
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
        """plist'i yükle (yüklüyse kickstart); relay sağlıklı olmazsa servisi geri çıkar (KeepAlive döngüsü olmasın)."""
        if not self.active():
            r = subprocess.run(["launchctl", "bootstrap", self._domain(), PLIST_PATH], capture_output=True, text=True)
            if r.returncode != 0: sys.exit(f"launchctl bootstrap başarısız: {r.stderr.strip()}")
        else:
            subprocess.run(["launchctl", "kickstart", "-k", f"{self._domain()}/{LAUNCHD_LABEL}"], capture_output=True)
        if not wait_health(port):
            self.stop()
            sys.exit(f"relay launchd altında başlamadı; servis geri çıkarıldı. log ({LOG_PATH}):\n{tail_log()}")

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
    """Linux: systemd kullanıcı servisi (Restart=always). Oturum açılmadan da başlaması için: loginctl enable-linger."""
    kind, supervised = "systemd --user", True

    @staticmethod
    def _ctl(*args): return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)

    def describe(self): return UNIT_PATH
    def installed(self): return os.path.exists(UNIT_PATH)
    def active(self): return self._ctl("is-active", "--quiet", UNIT_NAME).returncode == 0

    def install(self):
        unit = f"""[Unit]
Description=peerlink relay (Claude Code oturumlari arasi LAN mesajlasma)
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
        if r.returncode != 0: sys.exit(f"systemctl enable başarısız: {r.stderr.strip()}")

    def start(self, port):
        r = self._ctl("restart", UNIT_NAME)
        if r.returncode != 0: sys.exit(f"systemctl restart başarısız: {r.stderr.strip()}")
        if not wait_health(port):
            self.stop()
            sys.exit(f"relay systemd altında başlamadı; servis durduruldu. log ({LOG_PATH}):\n{tail_log()}")

    def stop(self): self._ctl("stop", UNIT_NAME)

    def remove(self):
        self._ctl("disable", "--now", UNIT_NAME)
        try: os.unlink(UNIT_PATH); removed = True
        except FileNotFoundError: removed = False
        self._ctl("daemon-reload")
        return removed


class WindowsStartup:
    """Windows: Başlangıç klasörüne gizli çalışan bir .vbs. Yönetici izni gerektirmez (schtasks /SC ONLOGON ister).
    Süreci denetlemez: çökerse yeniden başlamaz, bir sonraki oturum açılışında başlar."""
    kind, supervised = "Başlangıç klasörü", False

    @staticmethod
    def _path():
        appdata = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
        return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "peerlink.vbs")

    @staticmethod
    def _pythonw():
        d, name = os.path.split(sys.executable)
        w = os.path.join(d, "pythonw.exe")  # konsol penceresi açmaz; çıktı main()'de log dosyasına yönlenir
        return w if name.lower() in ("python.exe", "pythonw.exe") and os.path.exists(w) else sys.executable

    def describe(self): return self._path()
    def installed(self): return os.path.exists(self._path())
    def active(self): return False

    def install(self):
        q = lambda s: '""' + s + '""'  # VBScript dizesi içinde çift tırnak
        vbs = ('CreateObject("WScript.Shell").Run "' + q(self._pythonw()) + " " + q(runtime_relay_path()) + ' up", 0, False\r\n')
        os.makedirs(os.path.dirname(self._path()), exist_ok=True)
        with open(self._path(), "w", encoding="mbcs", newline="") as f: f.write(vbs)  # WScript ANSI kod sayfasıyla okur

    def start(self, port):
        logf = open(LOG_PATH, "ab")
        subprocess.Popen([self._pythonw(), runtime_relay_path(), "up"], stdout=logf, stderr=subprocess.STDOUT,
                         env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **detached_popen_kwargs())
        if not wait_health(port): sys.exit(f"relay başlamadı; log ({LOG_PATH}):\n{tail_log()}")

    def stop(self): pass  # denetleyen yok; relay'i stop_foreground_relay durdurur

    def remove(self):
        try: os.unlink(self._path()); return True
        except FileNotFoundError: return False


def _pick_service():
    if IS_MAC: return Launchd()
    if IS_WIN: return WindowsStartup()
    if sys.platform.startswith("linux") and shutil.which("systemctl"): return Systemd()
    return None


SERVICE = _pick_service()


def autostart_enabled(): return bool(SERVICE and SERVICE.installed())
def supervised_active(): return bool(SERVICE and SERVICE.supervised and SERVICE.active())
def supervised_enabled(): return bool(SERVICE and SERVICE.supervised and SERVICE.installed())


def stop_foreground_relay(port, secret=None):
    """up / up -d ile başlatılmış relay'i durdur. Önce zarif yol (yerel POST /shutdown; sinyalsiz, Windows'ta da çalışır),
    olmazsa pidfile, o da yoksa süreç taraması. Servis denetleyicisini ellemez. (pid | True | None, durdu mu) döner."""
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
        if a.action == "status": print(f"autostart: bu platformda desteklenmiyor ({sys.platform})"); return
        sys.exit(f"autostart bu platformda desteklenmiyor ({sys.platform}: launchd, systemd --user ve Windows Başlangıç klasörü var)")
    if a.action == "status":
        print(f"autostart: {'açık' if autostart_enabled() else 'kapalı'}  ({SERVICE.kind}: {SERVICE.describe()})")
        if SERVICE.supervised: print(f"servis:    {'yüklü' if SERVICE.active() else 'yüklü değil'}   relay: {'UP' if relay_health(port) else 'DOWN'}")
        else: print(f"relay:     {'UP' if relay_health(port) else 'DOWN'}")
        return
    if a.action == "on":
        need_secret(a, cfg)
        if SERVICE.supervised:
            # up -d ile başlatılmış relay varsa servis devralsın
            if relay_health(port) and not SERVICE.active():
                _, stopped = stop_foreground_relay(port, _secret_for_stop(a, cfg))
                if not stopped: sys.exit(f"port {port} üzerindeki mevcut relay durdurulamadı; 'peerlink down' dene")
            SERVICE.install(); SERVICE.start(port)
            where = runtime_relay_path()
            note = f" (çalışma kopyası: {RUNTIME_DIR})" if where.startswith(RUNTIME_DIR) and not REPO_DIR.startswith(RUNTIME_DIR) else ""
            print(f"autostart açık ({SERVICE.kind}): oturum açılışında başlar, çökerse yeniden başlatılır. relay UP (port {port}){note}")
        else:
            SERVICE.install()
            if not relay_health(port): SERVICE.start(port)
            print(f"autostart açık ({SERVICE.kind}): oturum açılışında başlar (çökerse kendiliğinden yeniden başlamaz). relay UP (port {port})")
    elif a.action == "off":
        removed = SERVICE.remove()
        if SERVICE.supervised:
            wait_health(port, want=False)
            print("autostart kapalı; relay durdu" + ("" if removed else " (kayıt zaten yoktu)") + ". Elle başlatmak için: peerlink up -d")
        else:
            print("autostart kapalı" + ("" if removed else " (kayıt zaten yoktu)") + "; çalışan relay'e dokunulmadı (durdurmak için: peerlink down)")


def cmd_update(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        sys.exit(f"{REPO_DIR} bir git deposu değil (pipx ile mi kuruldu?). Güncelleme: pipx install --force git+https://github.com/mehmetraufoguz/peerlink")
    before = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["git", "-C", REPO_DIR, "pull", "--ff-only", "-q"], capture_output=True, text=True)
    if r.returncode != 0: sys.exit(f"git pull başarısız: {r.stderr.strip()}")
    after = subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(f"repo: {before} -> {after}" + ("  (zaten güncel)" if before == after else ""), flush=True)
    # kurulum idempotent: CLI/skill/PATH onarılır; relay çalışıyorsa yeniden başlatılır
    skip_start = not (relay_health(port) or autostart_enabled())
    if IS_WIN:
        installer = os.path.join(REPO_DIR, "install.ps1")
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", installer]
        args += ["-NoStart"] if skip_start else []
    else:
        installer = os.path.join(REPO_DIR, "install.sh")
        args = ["bash", installer] + (["--no-start"] if skip_start else [])
    if os.path.exists(installer): subprocess.run(args)
    else: print(f"{os.path.basename(installer)} yok; yalnızca repo güncellendi")


def cmd_up(a, cfg):
    a.secret = need_secret(a, cfg)
    a.peer = peer_list(a, cfg)
    a.port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    a.bind = resolve(a, cfg, "bind", "0.0.0.0")
    a.label = resolve(a, cfg, "label", HOSTNAME)
    a.interval = float(resolve(a, cfg, "interval", 5))
    explicit_advertise = resolve(a, cfg, "advertise")
    # Elle verilmediyse relay yerel IP'yi çalışırken izler (Wi-Fi değişimi, geç gelen ağ); 127.0.0.1 yalnızca ağ hiç yokken başlangıç değeri.
    a.advertise = explicit_advertise or detect_local_ip() or "127.0.0.1"
    a.advertise_pinned = bool(explicit_advertise)
    a.state_path = os.path.join(os.path.dirname(os.path.abspath(a.config or CONFIG_PATH)), "state.json")
    h = relay_health(a.port)
    if h:
        via = SERVICE.kind if supervised_active() else f"pid {read_pid() or '?'}"
        print(f"relay zaten çalışıyor: label={h['label']} v{h['version']} port={a.port} ({via}); yeniden başlatmak için: peerlink restart")
        sys.exit(0)
    if supervised_enabled() and getattr(a, "daemon", False):
        SERVICE.start(a.port)
        print(f"relay {SERVICE.kind} altında başladı: label={a.label} port={a.port} log={LOG_PATH}"); return
    if getattr(a, "daemon", False):
        # Çocuk süreç için argümanları çözümlenmiş değerlerden kur (sys.argv'yi kopyalama: restart kendine dönerdi).
        # secret komut satırına yazılmaz (ps'te görünmesin); ortam değişkeniyle geçer.
        argv = (["--config", a.config] if a.config else []) + ["up", "--port", str(a.port), "--bind", a.bind,
                "--label", a.label, "--interval", str(a.interval)]
        if explicit_advertise: argv += ["--advertise", explicit_advertise]  # tespit edileni geçirme: çocuk kendisi izlesin
        for pr in a.peer: argv += ["--peer", pr]
        os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
        logf = open(LOG_PATH, "ab")
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + argv, stdout=logf, stderr=subprocess.STDOUT,
                             env={**os.environ, "PEERLINK_SECRET": a.secret, "PYTHONIOENCODING": "utf-8"}, **detached_popen_kwargs())
        for _ in range(30):
            time.sleep(0.2)
            if relay_health(a.port): break
        else:
            print(f"relay başlamadı; log: {LOG_PATH}"); sys.exit(1)
        print(f"relay arka planda: label={a.label} port={a.port} pid={p.pid} log={LOG_PATH}")
        return
    if not a.peer: log("uyarı: hiç eş (--peer) verilmedi; relay gelen mesajları kabul eder ama proxy oluşturmaz")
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
        print(f"relay durdu ({SERVICE.kind} servisinden çıkarıldı; autostart hâlâ açık, bir sonraki oturum açılışında ya da 'peerlink up -d' ile başlar)")
        return
    pid, stopped = stop_foreground_relay(port, _secret_for_stop(a, cfg))
    if not stopped:
        print("relay hâlâ cevap veriyor; süreci elle sonlandır (Windows: Görev Yöneticisi'nde python / pythonw; diğerleri: pkill -f 'relay.py up')"); sys.exit(1)
    cmd_clean(a, cfg)
    print("relay durdu" if pid else "relay zaten çalışmıyordu")


def cmd_restart(a, cfg):
    port = int(resolve(a, cfg, "port", DEFAULT_PORT))
    if supervised_enabled():
        if relay_health(port) and not SERVICE.active(): stop_foreground_relay(port, _secret_for_stop(a, cfg))  # eski up -d süreci
        SERVICE.start(port)
        cmd_clean(a, cfg)
        print(f"relay {SERVICE.kind} altında yeniden başladı (port {port})"); return
    cmd_down(a, cfg)
    a.daemon = True
    cmd_up(a, cfg)


def setup_stdio():
    """Windows: pythonw/Başlangıç klasörü altında konsol yoktur (sys.stdout None) -> log dosyasına yönlendir.
    Konsol kod sayfası (cp1254/cp437) Türkçe ya da '->' gibi karakterlerde patlamasın -> UTF-8."""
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
    ap.add_argument("--config", default=None, help=f"yapılandırma dosyası (varsayılan {CONFIG_PATH})")
    ap.add_argument("--version", action="version", version=f"peerlink {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--secret"); sp.add_argument("--port", type=int); sp.add_argument("--peer", action="append", default=[])
        return sp

    up = common(sub.add_parser("up", help="relay'i başlat; uzak oturumlar ListAgents'ta görünür"))
    up.add_argument("--bind"); up.add_argument("--advertise", help="bu makinenin LAN IP'si"); up.add_argument("--label"); up.add_argument("--interval", type=float)
    up.add_argument("-d", "--daemon", action="store_true", help=f"arka planda çalıştır (log: {LOG_PATH})")
    common(sub.add_parser("down", help="arka plandaki relay'i durdur ve proxy kayıtlarını temizle"))
    rs = common(sub.add_parser("restart", help="down + up -d (config değişince)"))
    rs.add_argument("--bind"); rs.add_argument("--advertise"); rs.add_argument("--label"); rs.add_argument("--interval", type=float)

    who = common(sub.add_parser("who", help="kim var: relay durumu, yerel oturumlar, proxy'ler, eşler"))
    who.add_argument("--host", help="yalnızca bu uzak makinenin oturumlarını listele")

    send = common(sub.add_parser("send", help="tek seferlik mesaj: peerlink send macB/\"Oturum adı\" \"metin\""))
    send.add_argument("--host", help="etiket yerine doğrudan uzak relay adresi"); send.add_argument("--label")
    send.add_argument("to", help="'etiket/oturum adı' (veya --host ile yalnızca ad)"); send.add_argument("text")

    pe = sub.add_parser("peer", help="eş makineleri yönet: add <host>... | rm <host>... | ls"); common(pe)
    pe.add_argument("action", choices=["add", "rm", "ls"]); pe.add_argument("hosts", nargs="*", help="HOST[:PORT] ya da Bonjour adı (Ad.local)")
    lb = sub.add_parser("label", help="bu makinenin etiketini göster/değiştir"); common(lb); lb.add_argument("name", nargs="?")
    se = sub.add_parser("secret", help="gizli anahtarı gizli sorarak kaydet (ya da --generate ile üret)"); common(se)
    se.add_argument("--generate", action="store_true")
    st = common(sub.add_parser("setup", help="etkileşimli eşleştirme: etiket, gizli anahtar, karşı makinenin IP'si sorulur; relay başlar"))
    st.add_argument("--label"); st.add_argument("--autostart", action="store_true", help="oturum açılışında otomatik başlat (sormadan)")
    st.add_argument("--no-start", action="store_true", help="yalnızca config'i yaz, relay'i başlatma")
    sub.add_parser("config", help="config'i göster (anahtar maskeli)")
    sub.add_parser("clean", help="ölü proxy kayıtlarını sil")
    au = common(sub.add_parser("autostart", help="oturum açılışında otomatik başlat (macOS launchd, Linux systemd --user, Windows Başlangıç klasörü): on | off | status"))
    au.add_argument("action", choices=["on", "off", "status"])
    common(sub.add_parser("update", help="repoyu güncelle (git pull) ve kurulumu yenile; relay çalışıyorsa yeniden başlat"))
    common(sub.add_parser("doctor", help="ortamı denetle: python, config, relay, eşler, güvenlik duvarı, ölü proxy'ler"))

    p = sub.add_parser("proxy")
    for f in ("--name", "--remote-host", "--remote-name", "--remote-label", "--local-host", "--label"): p.add_argument(f, required=True)
    p.add_argument("--secret", help="(dahili) normalde PEERLINK_SECRET ortam değişkeniyle gelir")
    p.add_argument("--remote-port", type=int, required=True); p.add_argument("--remote-pid", type=int, required=True)
    p.add_argument("--local-port", type=int, required=True); p.add_argument("--interval", type=float, default=5)

    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    {"up": cmd_up, "down": cmd_down, "restart": cmd_restart, "who": cmd_who, "send": cmd_send, "clean": cmd_clean,
     "doctor": cmd_doctor, "autostart": cmd_autostart, "update": cmd_update, "peer": cmd_peer, "label": cmd_label,
     "secret": cmd_secret, "config": cmd_config, "setup": cmd_setup, "proxy": lambda a, c: cmd_proxy(a)}[a.cmd](a, cfg)


if __name__ == "__main__":
    main()
