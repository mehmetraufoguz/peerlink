# peerlink

Claude Code oturumlarını **aynı LAN'daki başka bilgisayarlarla** mesajlaştırır. Uzak makinedeki
oturumlar bu makinede `ListAgents` çıktısında `<etiket>/<oturum adı>` olarak görünür ve normal
`SendMessage` ile yazılır; cevaplar da geri döner. Anthropic sunucularından geçmez, internet gerekmez.

> Claude Code'un yerleşik oturumlar arası mesajlaşması yalnızca aynı makinede çalışır (macOS/Linux'ta Unix domain
> socket, Windows'ta named pipe).
> Resmi "başka makine" yolu Remote Control'dür ve Anthropic sunucuları üzerinden geçer. Bu proje, yalnızca
> LAN içinde kalan bir alternatiftir. Belgelenmemiş bir yerel protokole dayanır; bkz. [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Nasıl çalışır

```
Makine A                                   Makine B
oturum X ──SendMessage "macB/Y"──▶ proxy(macB/Y) ──HTTP──▶ relay B ──socket/pipe──▶ oturum Y
oturum X ◀──socket/pipe── relay A ◀──HTTP── proxy(macA/X) ◀──SendMessage "macA/X"── oturum Y
```

Makineler arası taşıma HTTP'dir, bu yüzden macOS, Linux ve Windows makineler karışık eş olabilir. Yerel uç nokta
(oturumun dinlediği yer) işletim sistemine göre değişir:

| | Yerel uç nokta | Otomatik başlatma | Kurulum |
|---|---|---|---|
| macOS | Unix socket `/tmp/cc-socks/<pid>.sock` | launchd (`KeepAlive`) | `install.sh` |
| Linux | Unix socket `/tmp/cc-socks/<pid>.sock` | `systemd --user` (`Restart=always`) | `install.sh` |
| Windows | named pipe `\\.\pipe\LOCAL\cc-msg-<hex>` | Başlangıç klasörü (çökünce yeniden başlamaz) | `install.ps1` |

Bu fark `relay.py` içindeki tek "platform katmanında" toplanır; geri kalan kod platformdan habersizdir.

Her makinede bir `peerlink up` çalışır. Relay, eş makinelerin oturum listesini çeker ve her uzak
oturum için yerel bir **proxy oturum** süreci başlatır. Proxy, Claude Code'un oturum kayıt defterine
(`~/.claude/sessions/`) gerçek bir oturum gibi kaydolur ve kendi socket'inde (Windows'ta pipe'ında) dinler.
Proxy'ye yazılan çerçeve HTTP ile karşı relay'e gider; karşı relay onu hedef oturumun socket'ine
native protokolle teslim eder. Teslimatta `from` alanı, gönderenin karşı taraftaki proxy'sine yeniden
yazılır; cevap bu sayede aynı yoldan döner. Aynı yoldan alıcının makbuzları da döner: mesaj alıcıda
onay için tutulursa, reddedilirse, süresi dolarsa ya da düşerse gönderen Claude bunu native olarak görür
(normal teslimde makbuz yoktur). Proxy'ler hedefin idle/busy durumunu da aynalar.

## Hızlı başlangıç (iki makine)

Her iki makinede de aynı gizli anahtar, karşı tarafın IP'si ve makineye özgü bir etiket gerekir. Etiket,
uzak oturumların `ListAgents` çıktısında nasıl görüneceğini belirler (`macB/Super Frontend`).

```bash
# bir kez, herhangi bir makinede: ortak gizli anahtar üret
openssl rand -hex 24
```

Anahtar makineye değil, eşleşmeye aittir: **tek anahtar üretilir ve her makinede aynısı kullanılır.**
Her makine kendi anahtarını üretirse relay'ler birbirine 401 döner (`peerlink doctor` bunu
"gizli anahtar uyuşmuyor" diye gösterir).

```bash
# Makine A (192.168.1.10)
curl -fsSL https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.sh \
  | bash -s -- --secret <ANAHTAR> --peer 192.168.1.20 --label macA --autostart
```

```bash
# Makine B (192.168.1.20)
curl -fsSL https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.sh \
  | bash -s -- --secret <ANAHTAR> --peer 192.168.1.10 --label macB --autostart
```

`--autostart` relay'i oturum açılışında otomatik başlayacak şekilde kaydeder (macOS, Linux, Windows); istemiyorsan bayrağı atla,
relay yine arka planda başlar ama yeniden başlatmada `peerlink up -d` gerekir.
Kurulum bittiğinde relay arka planda çalışır ve `peerlink doctor` çıktısı görünür; her iki makinede de
"HAZIR" diyorsa iş tamam. Komut tekrar çalıştırılabilir: var olan kurulumu günceller, PATH'i onarır, config'i
yeniden yazar ve relay'i yeniden başlatır.

`bootstrap.sh` repoyu `~/.peerlink` altına klonlar (veya günceller) ve `install.sh`'i çalıştırır:
`~/.local/bin/peerlink` komutu (PATH'te değilse `~/.zshrc`/`~/.bashrc`'ye bir kez eklenir), `~/.claude/skills/peerlink` skill symlink'i ve
`~/.config/peerlink/config.json`. Bağımlılık yok; pipx varsa onu kullanır, yoksa klona işaret eden bir
sarmalayıcı yazar. Python 3.9+ ve git yeter.

`peerlink up -d` relay'i arka planda başlatır (log `~/.peerlink.log`); `peerlink down` durdurur,
`peerlink restart` config değişince yeniden başlatır. Birkaç saniye sonra `peerlink who` eşi `UP` göstermeli.

### Windows

PowerShell'de (yönetici izni gerekmez; Python 3.9+ ve git yeter):

```powershell
irm https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.ps1 -OutFile $env:TEMP\pl.ps1
& $env:TEMP\pl.ps1 -Secret <ANAHTAR> -Peer 192.168.1.10 -Label winA -Autostart
```

`install.ps1` `~\.local\bin\peerlink.cmd` komutunu (kullanıcı PATH'ine eklenir), `~\.claude\skills\peerlink` junction'ını
ve `~\.config\peerlink\config.json`'ı (yalnızca bu kullanıcıya açık) kurar. Diğer makinelerin relay'e ulaşması için
Windows güvenlik duvarında gelen TCP 7437'ye izin ver (`peerlink doctor` hazır komutu yazar; Özel ağ profili önerilir):

```powershell
New-NetFirewallRule -DisplayName peerlink -Direction Inbound -Protocol TCP -LocalPort 7437 -Action Allow -Profile Private
```

### Otomatik başlatma

```bash
peerlink autostart on        # ya da kurulum satırına --autostart / -Autostart ekle
```

- **macOS:** launchd kullanıcı servisi (`~/Library/LaunchAgents/com.peerlink.plist`): oturum açılışında başlar,
  çökerse yeniden başlatılır, `sudo` gerekmez. Repo `~/Documents`, `~/Desktop` ya da `~/Downloads` altındaysa launchd
  oradan okuyamaz (macOS gizlilik koruması); `autostart on` bu durumda `~/.peerlink` altına bir çalışma kopyası
  klonlar ve servisi oradan çalıştırır.
- **Linux:** `systemd --user` servisi (`~/.config/systemd/user/peerlink.service`, `Restart=always`). Oturum açmadan
  da başlaması için bir kez `loginctl enable-linger $USER` gerekir.
- **Windows:** Başlangıç klasörüne gizli çalışan bir `peerlink.vbs`. `schtasks /SC ONLOGON` yönetici izni
  istediği için kullanılmaz. Süreci denetlemez: relay çökerse bir sonraki oturum açılışına dek yeniden başlamaz.

`up`/`down`/`restart` servisi tanır: `down` servisi çıkarır (autostart açık kalır), `restart` servisi yeniden
başlatır, `autostart off` servisi kaldırır, `autostart status` durumu gösterir. `down` relay'i her platformda
yerel `POST /shutdown` ile zarif durdurur (Windows'ta sinyal yoktur), olmazsa süreci sonlandırır.

### Güncelleme

```bash
peerlink update              # git pull + kurulumu yenile + relay'i yeniden başlat
```

### Karşı makinedeki Claude oturumunun yapması gereken bir şey yok

Relay çalıştığı sürece oradaki her oturum otomatik olarak bu makinede `macB/<ad>` olarak görünür;
oturumun yeniden başlatılması, bir ayar açılması veya skill kurulması gerekmez. Skill yalnızca mesajı
**gönderen** tarafın Claude'una yardım eder: uzak oturumları nasıl bulacağını ve relay'i nasıl teşhis
edeceğini bilir. Alıcı taraf mesajı yerel bir peer'dan gelmiş gibi alır.

Oturumlara ad vermek işi kolaylaştırır: `claude --name "API"` ya da oturum içinde `/rename API`. Adsız
oturumlar `session-<pid>` olarak listelenir.

### Elle kurulum

```bash
git clone https://github.com/mehmetraufoguz/peerlink.git && cd peerlink
./install.sh --secret <ANAHTAR> --peer 192.168.1.20 --label macA   # argümansız: config'e dokunmaz
```

Windows'ta `.\install.ps1 -Secret <ANAHTAR> -Peer 192.168.1.20 -Label winA`. Kurulum yapmadan da çalışır:
`python3 -m peerlink <komut>` (Windows: `python -m peerlink <komut>`, repo kökünden).

## Kullanım

```bash
peerlink up -d                                   # relay'i arka planda başlat (log ~/.peerlink.log); -d'siz ön planda
peerlink down / restart                          # durdur / config değişince yeniden başlat
peerlink who                                     # relay durumu, yerel oturumlar, proxy'ler, eşlerdeki oturumlar
peerlink who --host 192.168.1.20                 # yalnızca o makinenin oturumları
peerlink send macB/"Super Frontend" "merhaba"    # proxy'siz tek seferlik gönderim (cevap dönmez)
peerlink doctor                                  # python, config, relay, eşler (401 / zaman aşımı / reddedildi), ölü proxy'ler
peerlink autostart on|off|status                 # oturum açılışında otomatik başlat (launchd / systemd --user / Windows Başlangıç)
peerlink update                                  # repoyu güncelle, kurulumu yenile, relay'i yeniden başlat
peerlink peer add Ayse-MacBook.local             # eş ekle / rm / ls  (relay çalışıyorsa kendiliğinden yeniden başlar)
peerlink label rauf                              # etiketi göster/değiştir
peerlink secret --generate | peerlink secret     # anahtar üret ya da gizli sorarak kaydet (ps/geçmişe düşmez)
peerlink config                                  # config'i göster (anahtar maskeli)
peerlink clean                                   # ölü proxy kayıtlarını temizle
```

### Yeni kişi eklemek

Kurulumu tekrar koşmak gerekmez. Yeni makine kurulumu her zamanki tek satırla yapılır (aynı anahtar, mevcut
makinelerin Bonjour adları `--peer` ile); mevcut makinelerde ise sadece:

```bash
peerlink peer add Ayse-MacBook.local
```

Relay kendiliğinden yeniden başlar, birkaç saniye içinde `ayse/...` oturumları görünür. Çıkarmak için `peer rm`.
Etiketler makine başına benzersiz olmalı; gizli anahtar grup başına tektir (herkes herkese güvenir).

### `peers` nasıl çalışır

`--peer HOST[:PORT]` tekrarlanabilir; config'te `peers` bir listedir. Her giriş **tek bir makinedir**, aralık ya
da CIDR yoktur ve otomatik keşif yapılmaz. `HOST` bir IP ya da ad olabilir; Mac'ler arasında IP yerine Bonjour adı
kullanmak IP değişimlerine dayanıklıdır: `--peer Kazim-MacBook-Pro.local` (adı karşı makinede `hostname` ile
öğren; `.local` adları macOS'ta ek kurulum gerektirmeden çözülür, Linux'ta Avahi gerekir). Relay her 5 saniyede listedeki her eşe `/sessions` sorar ve oradaki
oturumları aynalar. Üç makine için her makinede diğer ikisi listelenir. Port verilmezse 7437. Eşin kendi etiketi
(`label`) proxy adlarının önekidir ve makine başına benzersiz olmalıdır; `peerlink doctor` çakışmayı yakalar.

Relay çalıştıktan birkaç saniye sonra bir Claude Code oturumunda `ListAgents` çağır; `macB/...` satırları
belirir. `SendMessage` ile adı aynen kullanarak yaz.

Tek makinede deneme için relay kendi kendine eş olabilir:

```bash
peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote
```

## Claude Code skill'i

[skills/peerlink/SKILL.md](skills/peerlink/SKILL.md), bir Claude Code oturumuna uzak oturumları nasıl
bulacağını, mesaj atacağını ve relay'i nasıl kuracağını/teşhis edeceğini öğretir. Skill kendi kendine yeter:
`scripts/ensure.sh` peerlink'in kurulu olup olmadığını denetler, değilse `bootstrap.sh` ile kurar, sonra
`peerlink doctor` çalıştırır. Yani skill'i tek başına kuran bir oturum da işi sıfırdan tamamlayabilir.

```bash
npx skills add mehmetraufoguz/peerlink -g          # yalnızca skill (kod yok; ilk kullanımda ensure.sh kurar)
./install.sh                                        # repo'dan: ~/.claude/skills/peerlink -> bu klasöre symlink
```

[skills.sh](https://skills.sh) dizini ayrı bir yayınlama adımı istemez; `npx skills add <owner/repo>`
çalıştırıldıkça anonim telemetriyle otomatik listelenir. Skill, [Agent Skills](https://agentskills.io)
spesifikasyonuna uyar (`skills/<ad>/SKILL.md`, `name` klasör adıyla aynı).

## Güvenlik

- HTTP düz metindir. Yalnızca güvendiğin ağda kullan; gerekirse önüne TLS reverse proxy koy.
- Tüm istekler paylaşılan gizli anahtarla (`X-Peerlink-Secret`) doğrulanır. `/health` anahtarsızdır ve yalnızca etiket/sürüm döner.
- Uzak oturuma mesaj göndermek, o makinedeki Claude'u kullanıcısı adına çalıştırabilir. Claude Code'un
  `crossSessionInbound` ayarı (`accept`/`hold`/`refuse`) bu mesajlar için de geçerlidir; relay'den gelenler
  yerel bir peer'dan gelmiş gibi görünür.
- Proxy'ler kendi rastgele token'larıyla kaydolur; uzak oturumların gerçek token'ları ağa çıkmaz.

## Sınırlar

- Claude Code 2.1.296 ile test edildi. Kayıt defteri biçimi veya socket protokolü değişirse bozulabilir;
  `scripts/probe_listener.py` ile yeniden doğrulanır.
- Eş keşfi statik (`peers` listesi). mDNS yok.
- `notify_when_idle` gibi makine-içi özellikler proxy üzerinden çalışmaz.
- macOS'ta geliştirildi ve gerçek iki Mac arasında doğrulandı. Windows (Claude Code 2.1.325, Desktop) bu makinede
  gerçek bir oturumla doğrulandı (named pipe, teslimat ve cevap yolu); makineler arası Mac↔Windows ve Linux
  (`systemd --user`, socket dizini `/run/user/<uid>/cc-socks`) henüz canlı denenmedi.
- Windows'ta alıcı Claude'un makbuz/cevap pid doğrulamasının (macOS `LOCAL_PEERPID` karşılığı) gerçek Claude'da
  nasıl çalıştığı gözlenmedi; proxy yine de teslimatı `from` pipe'ını dinleyen süreçten yapar.

## Test

Gerçek oturum gerektirmez. Bkz. [docs/TESTING.md](docs/TESTING.md).

## Lisans

MIT
