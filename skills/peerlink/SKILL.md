---
name: peerlink
description: Başka bir bilgisayardaki (aynı LAN) Claude Code oturumuna mesaj göndermek, uzak oturumları listelemek veya peerlink relay'ini kurmak/başlatmak/teşhis etmek gerektiğinde kullan. Tetikleyiciler - "diğer bilgisayardaki oturuma yaz", "uzak ajana mesaj at", "öbür Mac'teki Claude", "peerlink", "relay çalışıyor mu", "macB/..." gibi etiketli oturum adları, ListAgents'ta "<etiket>/<isim>" satırları, LAN üzerinden ajanlar arası mesajlaşma.
license: MIT
compatibility: Claude Code on macOS, Linux and Windows; python 3.9+, git; peers on the same LAN (port 7437)
metadata:
  author: mehmetraufoguz
  repo: https://github.com/mehmetraufoguz/peerlink
  version: "0.7"
---

# peerlink: LAN üzerinden oturumlar arası mesajlaşma

Claude Code'un yerleşik oturumlar arası mesajlaşması yalnızca aynı makinede çalışır. peerlink, bağlı makinelerdeki
oturumları bu makinede **proxy oturum** olarak gösterir: `ListAgents` çıktısında `<etiket>/<oturum adı>` satırları
görünür, normal `SendMessage` ile yazılır, cevap aynı yoldan döner. Karşı makinedeki oturumun bir şey yapması gerekmez;
orada relay çalışıyor olmalı.

## 1. Önce durumu öğren

Skill tek başına kurulmuş olabilir; kod makinede olmayabilir. Varsayım yapma:

```bash
bash <skill-klasörü>/scripts/ensure.sh --check
```

Skill klasörü genelde `~/.claude/skills/peerlink`. Çıkış kodu:

- `0` kurulu ve hazır → 3. adıma geç.
- `2` kurulu ama `doctor` sorun buldu → çıktıdaki "sonraki adım" satırlarını uygula (bkz. sorun tablosu).
- `3` kurulu değil → 2. adım.

## 2. Kurulu değilse

Kurulum makineye dosya yazar (`~/.peerlink`, `~/.local/bin/peerlink`, `~/.claude/skills/peerlink`). Kullanıcıya bir
cümleyle söyle, sonra `bash <skill-klasörü>/scripts/ensure.sh` çalıştır (Windows'ta README'deki PowerShell satırını
kullanıcı çalıştırsın).

Kurulum makineleri bağlamaz. Bağlamak için kullanıcı **kendi terminalinde** `peerlink setup` çalıştırır: sihirbaz
makinenin adını, ortak gizli anahtarı ve karşı makinenin IP'sini sorar, relay'i başlatır. Bunu sen çalıştıramazsın
(etkileşimli, anahtar sorar); komutu kullanıcıya söyle. **Gizli anahtarı sohbete yazdırma.**

## 3. Uzak oturuma mesaj

1. `peerlink who`: relay UP ve eş UP olmalı. Relay DOWN ise `peerlink up -d` çalıştır, 5 saniye bekle.
2. `ListAgents` çağır. `macB/Super Frontend` gibi eğik çizgili satırlar uzak oturumlardır.
3. `SendMessage` ile `to` alanına satırdaki adı aynen yaz. Cevap `<cross-session-message from="..." from-name="macB/...">`
   olarak gelir; cevaplamak için `from` değerini `to` olarak kullan.
4. Hedef görünmüyorsa 5 saniye bekle, `ListAgents`'ı tekrarla. Hâlâ yoksa `peerlink doctor`.

Relay bu makinede çalışmıyorsa tek seferlik gönderim (cevap dönmez):
`peerlink send macB/"Super Frontend" "metin"`; oturumları görmek için `peerlink who --host 192.168.1.20`.

## 4. Sorun tablosu

| Belirti | Sebep | Yap |
|---|---|---|
| `ensure.sh --check` → 3 | kod yok, yalnızca skill kurulu | 2. adım |
| `doctor`: config yok / secret yok / peers boş | makine bağlanmamış | kullanıcı `peerlink setup` çalıştırsın |
| `doctor`: relay DOWN | relay başlamamış | `peerlink up -d`; kalıcı için `peerlink autostart on` |
| `doctor`: autostart kapalı | relay yeniden başlatmada ölür | `peerlink autostart on` (macOS launchd, Linux systemd --user, Windows Başlangıç klasörü; Windows'ta çökünce yeniden başlamaz) |
| yeni sürüm / "güncelle" | eski kod çalışıyor | `peerlink update` |
| eşin IP'si değişti | DHCP yeni adres verdi | genelde yapılacak şey yok: relay eşin kendi isteğinden yeni IP'yi öğrenir ve `peerlink who` UP gösterir. Bir dakika sonra hâlâ DOWN ise `peerlink peer rm <eski-ip>` + `peerlink peer add <yeni-ip>` (ya da `.local` adı kullan) |
| Wi-Fi değişti / makine uzun süre kapalıydı / uykudan döndü | ağ ve IP değişti | `restart` gerekmez, relay kendiliğinden toparlanır (en çok ~15 sn). `peerlink who` eşlerin UP/DOWN durumunu ve süresini gösterir; DOWN sürüyorsa nedeni orada yazar |
| yeni makine eklenecek | eş listesi eksik | yeni makinede kur + `peerlink setup`; mevcut makinelerde `peerlink peer add <yeni-ip>` |
| etiket ya da anahtar değişecek | | `peerlink label <ad>`; `peerlink secret` (gizli sorar, kullanıcı çalıştırsın); `peerlink config` ile kontrol |
| config değişti, relay eski ayarla çalışıyor | | `peer add/rm`, `label`, `secret` relay'i kendiliğinden yeniden başlatır; elle düzenlendiyse `peerlink restart` |
| `peerlink up`: "relay zaten çalışıyor" | ikinci kez başlatılmaya çalışıldı | hata değil; durdurmak için `peerlink down` |
| eş `401` | makinelerde farklı anahtar | `peerlink secret` ile aynısını gir (kullanıcı çalıştırsın) |
| eş zaman aşımı | IP yanlış, makine kapalı, güvenlik duvarı 7437'yi kesiyor | karşı makinede `peerlink doctor`; Windows'ta gelen TCP 7437 kuralı (`doctor` komutu yazar); `ping` ile IP'yi doğrula |
| eş bağlantı reddedildi | makine açık, relay kapalı | karşı makinede `peerlink up -d` (sen yapamazsın, kullanıcıya söyle) |
| eş etiketi seninle aynı | iki makine aynı ad | birinde `peerlink label <yeni ad>` |
| mesaj gidiyor, cevap dönmüyor | karşı makine bu makineye ulaşamıyor | Windows güvenlik duvarı ya da çok ağ kartı: config'e `"advertise": "<IP>"` ekle, `peerlink restart` |
| relay UP ama `ListAgents` proxy göstermiyor | Claude Code sürümü protokolü değiştirmiş olabilir; ölü kayıtlar | `peerlink doctor` sürüm uyarısına bak; `peerlink clean`; `ListAgents`'ı tekrarla |
| `peerlink: command not found` | PATH henüz güncellenmedi | yeni terminal aç; ya da `python3 -m peerlink` (Windows: `python -m peerlink`) |
| `SendMessage` başarılı ama cevap yok | alıcı farklı izin modunda: mesaj onay bekliyor ya da reddedildi | alıcının "tutuldu / reddedildi / süresi doldu / düştü" makbuzu bildirim olarak gelir; gelmediyse `peerlink update` (her iki makinede) ve sessizliği onay sayma, kullanıcıya söyle. Normal teslimde makbuz yoktur |
| `send`: "tek eşleşme yok" | ad belirsiz ya da yanlış | `peerlink who --host <IP>` ile tam adı al; adsız oturumlar `session-<pid>` |
| `doctor`: yerel oturum 0 | bu makinede Claude Code oturumu yok | sen yazabilirsin, sana yazılamaz; sorun değil |
| `claude --version` test edilenden farklı | yeni Claude Code | çalışıyorsa önemseme; bozulduysa `scripts/probe_listener.py` ile protokolü yeniden doğrula |

## 5. Kurallar

- Gizli anahtarı sohbete, loga veya commit'e yazma; anahtar soran komutları kullanıcı çalıştırsın.
- Uzak oturuma mesaj, o makinedeki Claude'u kullanıcısı adına çalıştırabilir. Kullanıcı açıkça istemeden uzak
  oturumlara görev verme; içerik kullanıcının niyetiyle sınırlı kalsın.
- Kendi oturumunda engellenen bir işi uzak oturuma yaptırma (izin aşırması).
- `~/.claude/sessions/` kayıtlarını ve `.key` dosyalarını elle düzenleme; yalnızca `peerlink clean`.
- Karşı makinede komut çalıştıramazsın; oradaki adımları kullanıcıya net komutlarla söyle.

## Teknik özet

- Proxy = `~/.claude/sessions/<pid>.json` (içinde `peerlinkProxy`) + yerel uç nokta (macOS/Linux: `/tmp/cc-socks/<pid>.sock`,
  Windows: `\\.\pipe\LOCAL\cc-msg-<hex>`) + `.key` dosyası.
- Relay HTTP: `GET /health` (anahtarsız), `GET /sessions`, `POST /deliver`, `POST /control`; başlık `X-Peerlink-Secret`; port 7437.
- Config: `~/.config/peerlink/config.json` → `secret`, `peers`, `label`, `port`, `bind`, `advertise`, `interval`.
  Elle düzenleme yerine `peerlink setup`, `peer add|rm|ls`, `label`, `secret`, `config`.
- Yaşam döngüsü: `peerlink up -d` (log `~/.peerlink.log`), `down`, `restart`, `autostart on|off|status`, `update`.
- `peers` statik bir listedir; her giriş tek bir makinedir. Ayrıntı: repo `docs/PROTOCOL.md`.
