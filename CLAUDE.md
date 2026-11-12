# peerlink

Claude Code oturumlarını LAN üzerinden mesajlaştıran relay. Tek dosya mantık: `peerlink/relay.py`.
Bağımlılık yok, Python 3.9+. Çalıştır: `python3 -m peerlink <komut>` veya kurulu `peerlink`.

- Protokol belgelenmemiş; `docs/PROTOCOL.md` gözlemle çıkarılmış tel formatını anlatır. Claude Code sürümü
  değişince `scripts/probe_listener.py` ile yeniden doğrula.
- `relay.py` içindeki `proxy` alt komutu relay tarafından `sys.executable <dosya> proxy ...` ile spawn edilir;
  modül kendi içinde kalmalı (relative import ekleme).
- Testler gerçek oturum gerektirmez: `python3 scripts/receipt_test.py` izole (geçici dizin) relay + sahte oturumlarla
  mesaj ve makbuz yollarını doğrular, çalışan relay'e dokunmaz; değişiklikten sonra bunu çalıştır.
  `scripts/roundtrip_test.py` elle gidiş-dönüş içindir. Adımlar `docs/TESTING.md`.
- Alıcı Claude makbuzu/cevabı yalnızca mesajı getiren süreçle `from` socket'ini dinleyen süreç aynı pid ise yazar:
  alıcıya teslimatı daima `from`'daki proxy süreci yapmalı (`deliver_via_proxy`), relay sürecinin kendisi değil.
- Skill: `skills/peerlink/SKILL.md`; `install.sh` bunu `~/.claude/skills/` altına symlink'ler. Skill `npx skills add` ile
  tek başına da kurulabilir; `skills/peerlink/scripts/` içindeki betikler repo'nun geri kalanına bağımlı olmamalı
  (kod yoksa `bootstrap.sh` URL'sinden kurarlar).
- Gizli anahtar hiçbir zaman loga veya çıktıya yazılmaz.
- Commit mesajları Conventional Commits: `feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`; kırıcı değişiklikte
  `!` ve `BREAKING CHANGE:` gövdesi. Özet satırı İngilizce, emirsiz, 72 karakter altı.
- `peerlink autostart on`: launchd servisi. Repo `~/Documents` altındaysa (geliştirme makinesi) servis `~/.peerlink`
  çalışma kopyasından çalışır; o kopya bu repodan klonlanır ve `autostart on`/`update` ile `git pull` edilir. Yani
  bu repoda commit'lenmemiş değişiklik servise yansımaz.
