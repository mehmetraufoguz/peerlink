# Claude Code oturumlar arası mesajlaşma protokolü (gözlemle çıkarılmış)

Claude Code 2.1.296, macOS. Resmi belge yalnızca `CLAUDE_CODE_MESSAGING_SOCKET`,
`CLAUDE_CODE_MESSAGING_TOKEN` ve ilk satırın `{"type":"auth","token":...}` olduğunu söyler.
Gerisi `scripts/probe_listener.py` ile yakalandı; kontrol çerçeveleri 2.1.296 ve 2.1.321 binary'lerinden okundu.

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

- `procStart` = `TZ=UTC ps -o lstart= -p <pid>` çıktısı. Eşleşmezse kayıt stale sayılır.
- Bilinmeyen ek alanlar (`peerlinkProxy`) yok sayılır.
- Yanında `<pid>.<sha256(messagingSocketPath)>.key` dosyası: `{"peerToken":"<32 hex>","procStart":"...","pidDomain":"darwin"}`, mod 600.
- Socket dizini beyaz listede olmalı: `/tmp/cc-socks(-N)?`, `/private/tmp/cc-socks(-N)?`, `/run/user/<uid>/cc-socks`.

`ListAgents`, kayıt defterini okur, pid canlılığını ve `procStart`'ı doğrular, bağlantı ile socket'i yoklar
(byte göndermeden). `status` alanı idle/busy olarak gösterilir.

## Tel formatı

Gönderen, alıcının `.key` dosyasından token'ı okur, socket'e bağlanır, iki satır newline-delimited JSON
yazar ve bağlantıyı kapatır. Ack beklemez.

```
{"type":"auth","token":"<alıcının peerToken'ı>"}
{"msgV":1,"msg_id":"<uuid>","type":"user",
 "message":{"role":"user","content":"<cross-session-message from=\"uds:/tmp/cc-socks/<gönderen pid>.sock\" from-session=\"<host session id>\" from-name=\"<gönderen adı>\" from-mode=\"prompting\">\n<metin>\n</cross-session-message>"},
 "priority":"next","from":"uds:/tmp/cc-socks/<gönderen pid>.sock"}
```

- Alıcı, token eşleşmezse sessizce düşürür (cevap yok).
- Alıcı Claude, cevap vermek için `from` özniteliğini `to` olarak kullanır; bu yüzden relay, teslimatta
  `from` ve `from-name` değerlerini karşı taraftaki proxy'ye göre yeniden yazar.
- `msg_id` tekrarları alıcı tarafında "duplicate" olarak düşürülebilir; relay orijinal `msg_id`'yi korur.

## Windows (Claude Code 2.1.325, Desktop; `scripts/probe_listener_win.py` ile doğrulandı)

Tel formatı (auth satırı + mesaj satırı, NDJSON, ack yok) macOS ile aynı; fark taşıma ve kayıt alanlarında:

- `messagingSocketPath` Unix socket değil **named pipe**: `\\.\pipe\LOCAL\cc-msg-<32 hex>`. Python'un Windows
  derlemesinde `socket.AF_UNIX` yok; istemci `open(path, "r+b", buffering=0)`, sunucu ctypes ile `CreateNamedPipeW`.
- `.key` dosya adındaki hash = `sha256(messagingSocketPath.lower())` (küçük harfe çevrilmiş yol). macOS'ta ham yol.
- Registry `pidDomain`: `win32:<hostname küçük harf>`; `.key` içinde `procStartFt` (FILETIME, 100 ns), `procStart` yerine;
  registry JSON'unda `procStart` da aynı FILETIME dizesi.
- `from` adresi `uds:\\.\pipe\LOCAL\cc-msg-<hex>` biçiminde: `uds:` öneki korunuyor, JSON'da ters eğik çizgiler kaçışlı.
- Alıcı pipe'a her ListAgents yoklamasında baytsız bağlanıp kapatır (macOS'takiyle aynı).
- Eşdeğer peer pid: `GetNamedPipeClientProcessId` (macOS `LOCAL_PEERPID` yerine). Makbuz `wrong-endpoint` kısıtı Windows'ta
  henüz canlı doğrulanmadı.
- `ps`, `os.kill(pid, 0)`, `launchctl`, `/tmp/cc-socks` Windows'ta yok; relay'in bunlara dayanan yerleri taşınmalı.

## Kontrol çerçeveleri (`type:"control"`)

Aşağıdakiler Claude Code 2.1.296 ve 2.1.321 binary'lerinin okunmasından çıkarıldı (canlı yakalanmadı).
`peer_message_status` 2.1.296'da zaten var. Çerçeve `{"type":"control","action":...}` biçimindedir, auth satırından
sonra bir mesaj gibi yazılır.

### `peer_message_status` (alıcı -> gönderen): relay destekler

Alıcı oturum, bir mesajı teslim etmeyip beklettiğinde ya da düşürdüğünde, mesajın `from` adresine makbuz yazar.
Gönderen Claude bunu "mesajın alıcıda onay bekliyor / reddedildi / süresi doldu / düştü" bildirimi olarak gösterir.
Koddan okunduğu kadarıyla normal bir teslimde makbuz yoktur ("okundu/görüldü" diye bir durum yok); yalnızca
tutma, ret ve düşme anlatılır. Canlı doğrulanmadı.

```
{"type":"control","action":"peer_message_status","status":"held","reason":"<insan okur metin>",
 "from":"uds:<alıcının socket'i>","orig_msg_id":"<gönderenin msg_id'si>", "msgV":1,"msg_id":"<uuid>"}
```

| `status` | Anlamı |
|---|---|
| `held` | Alıcının kullanıcısı onaylayana ya da ayar değişene dek tutuluyor (izin modu uyuşmazlığı veya `crossSessionInbound: hold`) |
| `delivered` | Daha önce tutulan mesaj onaylandı ve bırakıldı (yalnızca `held` sonrası; normal teslimde gönderilmez) |
| `denied` | Alıcının kullanıcısı reddetti |
| `expired` | Onay süresi doldu (`dialogExpiry`, varsayılan 5 dk); `status_detail:"refused"` ise `refused` sayılır |
| `refused` | Alıcıda özellik kapalı ya da `crossSessionInbound: refuse` |
| `dropped` | Alıcının inbox'ı düşürdü (hız sınırı, tekrar, döngü, dolu kuyruk); ek alanlar: `drop_reason` (örn. `queue-full`), `dropped_msg_ids` |

- Gönderen, `orig_msg_id`'yi son 200 gönderisiyle eşleştirir; eşleşmeyeni log'a yazıp yok sayar. Bu yüzden relay
  `msg_id`'yi hiç değiştirmez.
- Alıcı makbuzu yalnızca `from` adresi kendi socket'iyle aynı dizindeyse (ya da beyaz listedeki bir `cc-socks`
  dizininde `<pid>.sock` biçimindeyse) yazar; relay'in proxy yolları bunu sağlar.
- **pid kısıtı:** alıcı, mesajı getiren bağlantının pid'ini (macOS `LOCAL_PEERPID`, Linux `SO_PEERCRED`) kaydeder ve
  makbuzu yazarken `from` socket'ini dinleyen sürecin pid'inin AYNI olmasını ister; değilse yazmaz
  (`wrong-endpoint`). Bu yüzden relay teslimatı kendisi yapmaz: gönderenin proxy sürecine yaptırır
  (`peerlink_deliver`, aşağıda). macOS'ta pid yalnızca bağlantı açıkken okunabildiğinden (Claude Code'un kendi
  istemcisi bağlantıyı 150 ms açık tutar) `deliver_local` de kapatmadan önce 150 ms bekler.
- Relay yolu: alıcı makbuzu proxy'ye yazar -> proxy `POST /control` ile karşı relay'e iletir -> karşı relay,
  gönderenin yerel temsilcisi (alıcının proxy'si) üzerinden asıl gönderene bırakır. `from` alıcının proxy yoluna yeniden
  yazılır; yalnızca bilinen alanlar (`status`, `status_detail`, `reason`, `orig_msg_id`, `drop_reason`,
  `dropped_msg_ids`) iletilir.

### `peerlink_deliver` (relay -> proxy, peerlink'e özgü)

Claude Code bilmez. Relay, çerçeveyi alıcıya kendisi yazmak yerine `{"type":"peerlink_deliver","target_pid":N,"frame":{...}}`
satırını (proxy'nin auth satırıyla) proxy'nin socket'ine yazar; proxy çerçeveyi alıcıya kendi sürecinden teslim edip
`{"ok":true}` ya da `{"ok":false,"error":...}` döner. Proxy'ye ulaşılamazsa relay doğrudan teslime düşer (mesaj gider,
makbuz ulaşmayabilir).

### Gözlenen ama relay'in taşımadığı eylemler

- `notify_when_idle` (isteyen -> izlenen) ve `peer_idle_notice` (izlenen -> isteyen): "bu oturum boşa düşünce bir kez
  haber ver". `peerFeatures` içinde `notify_idle` varsa kullanılır; proxy'ler bunu ilan etmez, bu yüzden uzak
  oturumlar için Claude bu aboneliği hiç denemez. Yapılacaksa aynı pid kısıtı geçerlidir.
- `artifact_replies_yielded` (`artifact_yield` özelliği), `rename` (`{"action":"rename","name":...}`).

Relay `peer_message_status` dışındaki her `control` çerçevesini yok sayar ve loglar.
