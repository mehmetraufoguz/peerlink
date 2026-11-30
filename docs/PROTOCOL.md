# Claude Code oturumlar arası mesajlaşma protokolü

Gözlemle çıkarılmış biçim; Claude Code bunu belgelemez. Gözlenen sürümler: **2.1.296 / 2.1.321 (macOS)** ve **2.1.325
(Windows, Desktop)**. Resmi belge yalnızca `CLAUDE_CODE_MESSAGING_SOCKET`, `CLAUDE_CODE_MESSAGING_TOKEN` ve ilk satırın
`{"type":"auth","token":...}` olduğunu söyler. Gerisi `scripts/probe_listener.py` (Windows: `probe_listener_win.py`) ile
yakalandı; kontrol çerçeveleri 2.1.296 ve 2.1.321 binary'lerinden okundu. Claude Code sürümü değişince yeniden doğrula.

## Kayıt defteri

Her oturum `~/.claude/sessions/<pid>.json` yazar:

```json
{"pid":1253,"sessionId":"<uuid>","cwd":"/path","startedAt":1791528156018,
 "procStart":"Fri Oct  9 06:42:32 2026","version":"2.1.295","peerProtocol":1,
 "peerFeatures":["notify_idle","reply_across_default_dirs","artifact_yield"],
 "kind":"interactive","entrypoint":"cli","pidDomain":"darwin",
 "messagingSocketPath":"/tmp/cc-socks/1253.sock","name":"...","nameSource":"user",
 "nameSince":1791528160817,"updatedAt":1791800012039,"status":"busy","statusUpdatedAt":1791800012039}
```

Yanında `<pid>.<sha256(messagingSocketPath)>.key` dosyası bulunur: `{"peerToken":"<32 hex>", ...}`, yalnızca sahibi okuyabilir.
Bilinmeyen ek alanlar (`peerlinkProxy`) yok sayılır. `ListAgents`, kayıt defterini okur, pid canlılığını ve süreç başlangıcını
doğrular, uç noktayı baytsız bir bağlantıyla yoklar; `status` alanı idle/busy olarak gösterilir.

İşletim sistemine göre farklar:

| | macOS / Linux | Windows |
|---|---|---|
| Uç nokta (`messagingSocketPath`) | Unix socket `/tmp/cc-socks/<pid>.sock` | named pipe `\\.\pipe\LOCAL\cc-msg-<32 hex>` |
| Dizin beyaz listesi | `/tmp/cc-socks(-N)?`, `/private/tmp/cc-socks(-N)?`, `/run/user/<uid>/cc-socks` | yok (pipe adı) |
| `.key` dosya adındaki hash | `sha256(messagingSocketPath)` | `sha256(messagingSocketPath.lower())` |
| `pidDomain` | `darwin`, `linux` | `win32:<hostname küçük harf>` |
| Süreç başlangıcı | `procStart` = `TZ=UTC ps -o lstart= -p <pid>` çıktısı | `procStart` = süreç oluşturulma FILETIME'ı (100 ns, ondalık dize); `.key` içinde alan adı `procStartFt` |
| Öbür ucun pid'i | macOS `LOCAL_PEERPID`, Linux `SO_PEERCRED` | `GetNamedPipeClientProcessId` / `GetNamedPipeServerProcessId` |

Windows'ta Python'un `socket.AF_UNIX`'i yoktur; istemci `CreateFileW`, sunucu `CreateNamedPipeW` ile pipe açar.
`from` adresi `uds:` önekini korur: `uds:\\.\pipe\LOCAL\cc-msg-<hex>` (JSON'da ters eğik çizgiler kaçışlıdır).

## Tel formatı

Gönderen, alıcının `.key` dosyasından token'ı okur, uç noktaya bağlanır, iki satır newline-delimited JSON yazar ve
bağlantıyı kapatır. Ack beklemez. Biçim her platformda aynıdır.

```
{"type":"auth","token":"<alıcının peerToken'ı>"}
{"msgV":1,"msg_id":"<uuid>","type":"user",
 "message":{"role":"user","content":"<cross-session-message from=\"uds:<gönderenin uç noktası>\" from-session=\"<host session id>\" from-name=\"<gönderen adı>\" from-mode=\"prompting\">\n<metin>\n</cross-session-message>"},
 "priority":"next","from":"uds:<gönderenin uç noktası>"}
```

- Token eşleşmezse alıcı çerçeveyi sessizce düşürür (cevap yok).
- Alıcı Claude cevap vermek için `from` özniteliğini `to` olarak kullanır; bu yüzden relay teslimatta `from` ve
  `from-name` değerlerini karşı taraftaki proxy'ye göre yeniden yazar.
- Alıcı aynı `msg_id`'yi ikinci kez görürse `dropped` sayar; relay orijinal `msg_id`'yi korur ve bir çerçeveyi iki kez teslim etmemelidir.

## Makbuz çerçevesi (`peer_message_status`, alıcı → gönderen)

Çerçeve `{"type":"control","action":"peer_message_status",...}` biçimindedir ve auth satırından sonra bir mesaj gibi yazılır.
Alıcı oturum bir mesajı bekletirse ya da düşürürse bunu mesajın `from` adresine yazar. Normal bir teslimde makbuz yoktur
("okundu" diye bir durum yok). 2.1.296 ve 2.1.321 binary'lerinden okundu; macOS'ta canlı doğrulandı, Windows'ta gözlenmedi.

```
{"type":"control","action":"peer_message_status","status":"held","reason":"<insan okur metin>",
 "from":"uds:<alıcının uç noktası>","orig_msg_id":"<gönderenin msg_id'si>","msgV":1,"msg_id":"<uuid>"}
```

| `status` | Anlamı |
|---|---|
| `held` | Alıcının kullanıcısı onaylayana ya da ayar değişene dek tutuluyor (izin modu uyuşmazlığı, `crossSessionInbound: hold`) |
| `delivered` | Tutulan mesaj onaylandı ve bırakıldı (yalnızca `held` sonrası) |
| `denied` | Alıcının kullanıcısı reddetti |
| `expired` | Onay süresi doldu (`dialogExpiry`, varsayılan 5 dk) |
| `refused` | Alıcıda özellik kapalı ya da `crossSessionInbound: refuse` |
| `dropped` | Alıcının inbox'ı düşürdü (hız sınırı, tekrar, döngü, dolu kuyruk); ek alanlar `drop_reason`, `dropped_msg_ids` |

Gönderen `orig_msg_id`'yi son 200 gönderisiyle eşleştirir; eşleşmeyeni log'a yazıp yok sayar, bu yüzden relay `msg_id`'yi
hiç değiştirmez.

### pid kısıtı

Alıcı, mesajı getiren bağlantının pid'ini kaydeder ve makbuzu yazarken `from` uç noktasını dinleyen sürecin pid'inin
**aynı** olmasını ister; değilse yazmaz (`wrong-endpoint`). Bu yüzden relay teslimatı kendisi yapmaz, gönderenin proxy
sürecine yaptırır (`peerlink_deliver`, aşağıda). macOS ve Windows'ta pid yalnızca bağlantı açıkken okunabildiğinden
Claude Code'un kendi istemcisi bağlantıyı 150 ms açık tutar; `deliver_local` de kapatmadan önce 150 ms bekler.
Windows'ta bu kısıtın gerçek Claude'da nasıl uygulandığı gözlenmedi.

### Relay üzerinden makbuz yolu

Alıcı makbuzu proxy'ye yazar → proxy `POST /control` ile karşı relay'e iletir → karşı relay, gönderenin yerel temsilcisi
(alıcının proxy'si) üzerinden asıl gönderene bırakır. `from` alıcının proxy yoluna yeniden yazılır; yalnızca bilinen
alanlar (`status`, `status_detail`, `reason`, `orig_msg_id`, `drop_reason`, `dropped_msg_ids`) iletilir. Makbuz olmayan
her `control` çerçevesi yok sayılır ve loglanır.

## `peerlink_deliver` (relay → proxy, peerlink'e özgü)

Claude Code bilmez. Relay, çerçeveyi alıcıya kendisi yazmak yerine `{"type":"peerlink_deliver","target_pid":N,"frame":{...}}`
satırını (proxy'nin auth satırıyla) proxy'nin uç noktasına yazar. Proxy çerçeveyi alıcıya kendi sürecinden teslim edip
`{"ok":true}` ya da `{"ok":false,"error":...}` döner. Proxy'ye ulaşılamazsa relay doğrudan teslime düşer (mesaj gider,
makbuz ulaşmayabilir). Proxy her bağlantıyı ayrı iş parçacığında işler: kendi HTTP isteğini beklerken `peerlink_deliver`'a da
bakabilmelidir, yoksa relay zaman aşımına uğrar ve aynı çerçeve iki kez teslim edilir.

## Relay HTTP uçları (peerlink'e özgü)

Hepsi `X-Peerlink-Secret` ister (`/health` hariç). `GET /sessions`, `POST /deliver`, `POST /control`, `POST /shutdown`
(yalnızca loopback) ve `GET /status` (relay'in kendi izleme durumu: yerel adres, ağ, eşlerin UP/DOWN süresi, bekçi sayaçları;
`peerlink who` ve `doctor` bunu gösterir). Relay ve proxy'ler isteklere `X-Peerlink-Label: <etiket>` başlığını ekler; alıcı
relay, o etikette bir eşi biliyorsa isteğin geldiği IP'yi o eşin olası adresi olarak hatırlar (eşin IP'si değiştiyse ona yine
ulaşılsın diye). Başlık yoksa ya da etiket bilinmiyorsa hiçbir şey öğrenilmez.

## Gözlenen ama taşınmayan eylemler

- `notify_when_idle` (isteyen → izlenen) ve `peer_idle_notice` (izlenen → isteyen): "bu oturum boşa düşünce bir kez haber
  ver". `peerFeatures` içinde `notify_idle` varsa kullanılır; proxy'ler bunu ilan etmez, bu yüzden uzak oturumlar için
  Claude bu aboneliği denemez.
- `artifact_replies_yielded` (`artifact_yield` özelliği) ve `rename` (`{"action":"rename","name":...}`).
