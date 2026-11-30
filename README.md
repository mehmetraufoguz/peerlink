# peerlink

Claude Code oturumlarını **aynı ağdaki başka bilgisayarlarla** konuşturur. Uzak makinedeki oturumlar bu makinede
`ListAgents` çıktısında `<makine adı>/<oturum adı>` olarak görünür; normal `SendMessage` ile yazarsın, cevap geri gelir.
Mesajlar yalnızca yerel ağda dolaşır, Anthropic sunucularından ve internetten geçmez.

macOS, Linux ve Windows'ta çalışır; makineler karışık olabilir (Mac ↔ Windows gibi).

## Kurulum

Gereken: **Python 3.9+** ve **git**. Her makinede iki adım.

### 1. Kur

**macOS / Linux** (Terminal):

```bash
curl -fsSL https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.sh | bash
```

**Windows** (PowerShell):

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.ps1)))
```

Bu komut `peerlink` komutunu ve Claude Code skill'ini kurar. Henüz hiçbir makineyle bağlamaz. Bittikten sonra
**yeni bir terminal aç** (komutun tanınması için).

### 2. Bağla

```
peerlink setup
```

Üç şey sorar:

| Soru | Ne yazacaksın |
|---|---|
| **Bu makinenin adı** | Kısa bir ad: `macA`, `ofis-pc`. Diğer makinelerde oturumların `macA/<oturum>` diye görünür. Her makinede farklı olmalı. |
| **Gizli anahtar** | Tüm makinelerde **aynı** olan bir parola. **İlk makinede boş bırak:** yeni bir anahtar üretip ekranda gösterir. **Diğer makinelerde** o anahtarı yaz (yazarken görünmez, yapıştırabilirsin). |
| **Karşı makinenin IP'si** | Bağlanacağın makinenin yerel IP'si, örneğin `192.168.1.20`. Birden fazlaysa virgülle ayır. |

Sonra config'i yazar, relay'i başlatır, isterse oturum açılışında otomatik başlamasını ayarlar ve kontrol çıktısı verir.
`HAZIR` yazıyorsa o makine tamamdır.

IP'yi öğrenmek için karşı makinede: macOS `ipconfig getifaddr en0` · Linux `hostname -I` · Windows `ipconfig`
(IPv4 adresi).

### İki makine örneği

Mac'in IP'si `192.168.1.10`, Windows'unki `192.168.1.20`.

| | Mac'te `peerlink setup` | Windows'ta `peerlink setup` |
|---|---|---|
| Ad | `macA` | `winB` |
| Anahtar | boş bırak, çıkan anahtarı not al | Mac'te çıkan anahtarı yaz |
| IP | `192.168.1.20` | `192.168.1.10` |

Her makine **diğerinin** IP'sini girer. Üç makine olursa her biri diğer ikisini girer.

### Windows: güvenlik duvarı

Diğer makinelerin Windows'a ulaşabilmesi için gelen bağlantıya izin ver (bir kez, **yönetici** PowerShell'de).
Yapmazsan mesajlar yalnızca Windows'tan çıkar, geri dönmez:

```powershell
New-NetFirewallRule -DisplayName peerlink -Direction Inbound -Protocol TCP -LocalPort 7437 -Action Allow -Profile Private
```

Ağın "Özel" olmalı (`Get-NetConnectionProfile` çıktısında `NetworkCategory : Private`). "Public" ise komuttaki
`-Profile Private` yerine `-Profile Any` yaz.

## Kullanım

Bağlandıktan sonra Claude Code oturumunda:

1. `ListAgents` çağır: `macB/Super Frontend` gibi eğik çizgili satırlar uzak oturumlardır.
2. `SendMessage` ile `to` alanına o adı aynen yaz. Cevap aynı yoldan gelir.

Oturumlara ad vermek işi kolaylaştırır: `claude --name "API"` ya da oturum içinde `/rename API`. Adsız oturumlar
`session-<pid>` olarak listelenir. Karşı makinedeki oturumun hiçbir şey yapması gerekmez; orada relay çalışıyor olması yeter.

### Komutlar

| Komut | Ne yapar |
|---|---|
| `peerlink setup` | Bu makineyi bağlar (ad, anahtar, IP sorar), relay'i başlatır |
| `peerlink who` | Relay durumu, yerel oturumlar, uzak oturumlar |
| `peerlink doctor` | Kurulumu denetler, sorun varsa ne yapacağını söyler |
| `peerlink peer add <IP>` / `peer rm <IP>` / `peer ls` | Bağlı makineleri yönet (relay kendiliğinden yeniden başlar) |
| `peerlink up -d` / `down` / `restart` | Relay'i başlat / durdur / yeniden başlat |
| `peerlink autostart on` / `off` / `status` | Oturum açılışında otomatik başlat |
| `peerlink update` | Son sürüme güncelle |
| `peerlink label [ad]` / `secret` / `config` | Adı göster-değiştir / anahtarı değiştir / config'i göster |
| `peerlink send macB/"Oturum" "metin"` | Relay'siz tek seferlik mesaj (cevap dönmez) |
| `peerlink clean` | Ölü kayıtları temizle |

Yeni bir makine eklemek için yeni makinede kur ve `peerlink setup` çalıştır; mevcut makinelerde yalnızca
`peerlink peer add <yeni makinenin IP'si>` yeterli.

### Otomatik başlatma

`peerlink setup` bunu sorar; sonradan `peerlink autostart on`. macOS'ta launchd, Linux'ta `systemd --user`
(oturum açmadan başlaması için bir kez `loginctl enable-linger $USER`), Windows'ta Başlangıç klasörü kullanılır.
macOS ve Linux relay'i çökerse yeniden başlatır; Windows'ta bir sonraki oturum açılışını bekler.

### Kendi kendini onarma

Uzun süre kapalı kalan ya da Wi-Fi değiştiren bir makinede `peerlink restart` gerekmez; relay kendi durumunu izler ve
düzeltir:

| Durum | Relay ne yapar |
|---|---|
| Relay ağ gelmeden başladı ya da Wi-Fi değişti (bu makinenin IP'si değişti) | IP'yi her turda yeniden bulur; değişince proxy'leri yeni adresle yeniden kurar. Ağ yokken bekler, gelince devam eder. Config'te elle `advertise` verdiysen o sabit kalır |
| Eş makineye ulaşılamıyor (kapalı, başka ağda, `.local` adı çözülmüyor) | Her turda yeniden dener, aralığı kısa tutar (en çok ~15 sn). Önceden çözülen IP'yi ve eşin kendi isteğinden öğrendiği IP'yi de dener; eşin IP'si DHCP ile değişse bile bu makineye bir kez istek atması yeter. Çalışan adres değişince proxy'leri taşır |
| Makine uykudan döndü | Uyanışı algılar, beklemeden eşleri yoklar |
| Proxy süreci yaşıyor ama kaydı/socket'i silinmiş ya da yanıt vermiyor | Proxy'yi yeniden doğurur |
| İzleme döngüsü hata verdi ya da takıldı | Döngü hatada ölmez; takılırsa bekçi yenisini başlatır |

Durumu görmek için `peerlink who` (adres, ağ, eşlerin UP/DOWN süresi) ya da `peerlink doctor`. Olanlar `~/.peerlink.log`'a
yazılır; eş erişilemezse yalnızca bir kez, sonra en çok 10 dakikada bir. Hatırlanan eş IP'leri `~/.config/peerlink/state.json`
içindedir (elle düzenlenmez, silinebilir). Bunlar config'i değiştirmez; yalnızca `peers` listesini ya da `advertise`'ı
elle değiştirdiysen `peerlink restart` gerekir.

### Güncelleme

```
peerlink update
```

## Sorun giderme

Önce `peerlink doctor` çalıştır; sorunu ve çözümü yazar. Sık karşılaşılanlar:

| Belirti | Sebep ve çözüm |
|---|---|
| `peerlink` komutu bulunamadı | Yeni bir terminal aç. Olmazsa: `python3 -m peerlink ...` (Windows: `python -m peerlink ...`) |
| `eş ... 401` | Makinelerdeki anahtar farklı. `peerlink secret` ile aynısını gir |
| `eş ... zaman aşımı` | IP yanlış, makine kapalı ya da güvenlik duvarı 7437'yi kesiyor (Windows: yukarıdaki kural) |
| `eş ... bağlantı reddedildi` | Makine açık ama orada relay çalışmıyor (`peerlink up -d`) |
| `eş etiketi seninle aynı` | İki makine aynı adı seçmiş; birinde `peerlink label <yeni ad>` |
| Mesaj gidiyor, cevap dönmüyor | Karşı makine bu makineye ulaşamıyor: Windows güvenlik duvarı ya da yanlış ağ kartı. Çok ağ kartı olan Windows'ta config'e `"advertise": "<bu makinenin IP'si>"` ekle ve `peerlink restart` |
| Uzak oturumlar `ListAgents`'ta yok | 5 saniye bekle; olmazsa `peerlink who` ve `peerlink doctor`. Eş DOWN görünüyorsa relay kendiliğinden yeniden dener, `restart` gerekmez |

Log dosyası: `~/.peerlink.log`.

## Nasıl çalışır

```
Makine A                                     Makine B
oturum X ──SendMessage "B/Y"──▶ proxy(B/Y) ──HTTP──▶ relay B ──▶ oturum Y
oturum X ◀── relay A ◀──HTTP── proxy(A/X) ◀──SendMessage "A/X"── oturum Y
```

Her makinede bir relay çalışır. Relay, bağlı makinelerin oturum listesini çeker ve her uzak oturum için yerel bir
**proxy oturum** başlatır; proxy, Claude Code'un oturum kayıt defterine (`~/.claude/sessions/`) gerçek bir oturum
gibi kaydolur. Proxy'ye yazılan mesaj HTTP ile karşı relay'e gider, o da hedef oturuma Claude Code'un kendi yerel
protokolüyle teslim eder. Cevaplar ve alıcının makbuzları (mesaj onay için tutuldu, reddedildi, süresi doldu, düştü)
aynı yoldan döner.

Makineler arası taşıma HTTP'dir (port 7437), bu yüzden işletim sistemleri karışık olabilir. Yalnızca makinenin
**içindeki** uç nokta işletim sistemine göre değişir:

| | Yerel uç nokta | Otomatik başlatma |
|---|---|---|
| macOS | Unix socket `/tmp/cc-socks/<pid>.sock` | launchd |
| Linux | Unix socket `/tmp/cc-socks/<pid>.sock` | systemd --user |
| Windows | named pipe `\\.\pipe\LOCAL\cc-msg-<hex>` | Başlangıç klasörü |

Bu fark `peerlink/relay.py` içindeki tek bir "platform katmanında" toplanır. Protokol Claude Code tarafından
belgelenmemiştir; gözlemle çıkarılmış biçimi [docs/PROTOCOL.md](docs/PROTOCOL.md) anlatır.

## Güvenlik

- Tüm istekler paylaşılan gizli anahtarla (`X-Peerlink-Secret`) doğrulanır. Anahtar yalnızca bu kullanıcının
  okuyabildiği config dosyasında durur, loga yazılmaz.
- HTTP düz metindir: yalnızca güvendiğin ağda kullan, gerekirse önüne TLS reverse proxy koy.
- Uzak oturuma mesaj göndermek, o makinedeki Claude'u kullanıcısı adına çalıştırabilir. Claude Code'un
  `crossSessionInbound` ayarı (`accept` / `hold` / `refuse`) bu mesajlar için de geçerlidir.
- Proxy'ler kendi rastgele token'larıyla kaydolur; uzak oturumların gerçek token'ları ağa çıkmaz.

## Sınırlar

- Claude Code 2.1.296 (macOS) ve 2.1.325 (Windows) ile gözlendi. Kayıt defteri biçimi ya da protokol değişirse
  bozulabilir; `scripts/probe_listener.py` (Windows: `probe_listener_win.py`) ile yeniden doğrulanır.
- İki Mac arasında gerçek oturumlarla denendi. Windows bu makinede gerçek oturumla denendi; Mac ↔ Windows ve Linux
  henüz canlı denenmedi.
- Makineler elle girilen IP ile bağlanır; otomatik keşif yok.
- `notify_when_idle` gibi makine-içi özellikler uzak oturumlarda çalışmaz.

## Geliştirici

```
git clone https://github.com/mehmetraufoguz/peerlink.git && cd peerlink
python3 -m peerlink setup        # kurmadan doğrudan çalıştır (Windows: python -m peerlink)
python3 scripts/receipt_test.py  # testler: gerçek oturum gerekmez
```

Testler ve elle denemeler: [docs/TESTING.md](docs/TESTING.md). Claude Code skill'i: [skills/peerlink](skills/peerlink/SKILL.md)
(`npx skills add mehmetraufoguz/peerlink -g` ile tek başına da kurulur). Lisans: MIT.
