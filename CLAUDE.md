# peerlink

Claude Code oturumlarını LAN üzerinden mesajlaştıran relay. Tek dosya mantık: `peerlink/relay.py`.
Bağımlılık yok, Python 3.9+. Çalıştır: `python3 -m peerlink <komut>` (Windows: `python -m peerlink`) veya kurulu `peerlink`.
macOS, Linux ve Windows desteklenir.

- Protokol belgelenmemiş; `docs/PROTOCOL.md` gözlemle çıkarılmış tel formatını anlatır. Claude Code sürümü
  değişince `scripts/probe_listener.py` ile yeniden doğrula.
- `relay.py` içindeki `proxy` alt komutu relay tarafından `sys.executable <dosya> proxy ...` ile spawn edilir;
  modül kendi içinde kalmalı (relative import ekleme).
- İşletim sistemine bağlı her şey (IPC: Unix socket / Windows named pipe, süreç yardımcıları, servis: launchd /
  systemd / Windows Başlangıç) `relay.py` içindeki "platform layer" bölümünde ve `SERVICE` sınıflarında toplanır;
  geri kalan koda `socket.AF_UNIX`, `os.kill(pid, 0)` (Windows'ta süreci SONLANDIRIR!), `ps`, `launchctl`, `/tmp`,
  `start_new_session`, `chmod` gibi platforma özgü çağrı ekleme; arayüzü genişlet. Dosya okuyup yazarken `encoding="utf-8"`
  ver (`read_json`/`write_json`). Windows'ta pipe yolları ters eğik çizgi içerir: `re.sub` yerine koyma dizesinde lambda kullan.
- Testler gerçek oturum gerektirmez: `python3 scripts/receipt_test.py` izole (geçici dizin) relay + sahte oturumlarla
  mesaj ve makbuz yollarını doğrular, çalışan relay'e dokunmaz; değişiklikten sonra bunu çalıştır (mümkünse her platformda; yeşil sonuç diğer platform için kanıt değil).
  `scripts/selfheal_test.py` relay'in kendi kendini onarmasını (IP değişimi, eş adresi, uyku, bozuk proxy, takılan döngü) aynı
  yalıtımla sınar; `Relay` izleme/onarma mantığına dokununca onu da çalıştır. `scripts/roundtrip_test.py` elle gidiş-dönüş
  içindir. Adımlar `docs/TESTING.md`.
- Alıcı Claude makbuzu/cevabı yalnızca mesajı getiren süreçle `from` socket'ini dinleyen süreç aynı pid ise yazar:
  alıcıya teslimatı daima `from`'daki proxy süreci yapmalı (`deliver_via_proxy`), relay sürecinin kendisi değil.
- Kurulum betikleri (`install.sh` / `install.ps1`, `bootstrap.*`) yalnızca kurar (komut + skill) ve argüman almaz;
  makineleri bağlamak ayrı ve etkileşimli: `peerlink setup` (ad, gizli anahtar, karşı IP sorar). Anahtar komut satırına
  yazdırılmaz.
- `bootstrap.ps1` / `bootstrap.sh` yorumsuz, yalnızca ASCII ve BOM'suz kalmalı: `irm`/`curl` ile ham olarak çalıştırılırlar;
  baştaki BOM ya da yanlış çözümlenen karakter ayrıştırma hatası verir. Kullanım bilgisi README'dedir. `install.ps1` ise
  dosyadan çalışır ve BOM'lu olmalı (Windows PowerShell 5.1 BOM'suz dosyayı ANSI okur).
- Skill: `skills/peerlink/SKILL.md`; `install.sh` bunu `~/.claude/skills/` altına symlink'ler (Windows: junction). Skill `npx skills add` ile
  tek başına da kurulabilir; `skills/peerlink/scripts/` içindeki betikler repo'nun geri kalanına bağımlı olmamalı
  (kod yoksa `bootstrap.sh` URL'sinden kurarlar).
- Gizli anahtar hiçbir zaman loga veya çıktıya yazılmaz (tek istisna: `peerlink setup` / `secret --generate`, yeni
  ürettiği anahtarı kullanıcı diğer makineye taşısın diye bir kez terminale yazar).
- Commit mesajları Conventional Commits: `feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`; kırıcı değişiklikte
  `!` ve `BREAKING CHANGE:` gövdesi. Özet satırı İngilizce, emirsiz, 72 karakter altı.
- `peerlink autostart on` macOS'ta launchd servisidir (Linux: systemd --user, Windows: Başlangıç klasörü). Repo `~/Documents` altındaysa (geliştirme makinesi) servis `~/.peerlink`
  çalışma kopyasından çalışır; o kopya bu repodan klonlanır ve `autostart on`/`update` ile `git pull` edilir. Yani
  bu repoda commit'lenmemiş değişiklik servise yansımaz.
