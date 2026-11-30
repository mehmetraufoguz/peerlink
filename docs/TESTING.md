# Test

Gerçek Claude oturumu gerekmez. Komutlar repo kökünden çalışır.

## Otomatik test

```
python3 scripts/receipt_test.py        # Windows: python scripts\receipt_test.py
```

Çıkış kodu 0 ise hepsi geçti (yaklaşık 8 saniye). Test macOS, Linux ve Windows'ta aynı betiktir; her platformda ayrıca
çalıştır, bir platformdaki yeşil sonuç diğeri için kanıt değildir.

Relay, proxy'ler ve iki sahte oturum geçici bir dizinde çalışır (`PEERLINK_SESS_DIR`, `PEERLINK_SOCK_DIR`). Gerçek
`~/.claude/sessions`, `~/.config/peerlink` ve çalışan relay'e dokunulmaz. Taşıma (Unix socket ya da Windows named pipe)
relay'in kendi platform katmanından geldiği için test üretimle aynı kodu sınar.

Sahte alıcı gerçek Claude'un makbuz davranışını taklit eder: mesajı getiren bağlantının pid'ini kaydeder ve makbuzu
yazarken `from` adresini dinleyen sürecin aynı pid olmasını şart koşar (değilse `wrong-endpoint` kaydeder).

Doğrulananlar:

- Mesaj alıcıya ulaşır ve `from` göndericinin proxy'sine yeniden yazılır.
- Alıcıya, `from` adresini dinleyen proxy süreci bağlanır (pid kısıtı).
- `held` → `delivered`, `denied` ve `dropped` (`drop_reason`, `dropped_msg_ids` korunarak) makbuzları göndericiye ulaşır.
- Cevap yolu çalışır (PING → PONG).
- `rename` gibi makbuz olmayan `control` çerçeveleri iletilmez.
- `POST /shutdown` relay'i durdurur ve proxy kayıt dosyalarını siler.

Testin bir şey ölçtüğünü görmek için teslimatı relay'e geri çevir (`hand_over` içinde `if px:` → `if False:`):
pid kısıtı ve makbuz adımları düşmelidir.

## Kendi kendini onarma testi

```
python3 scripts/selfheal_test.py       # Windows: python scripts\selfheal_test.py
```

Yaklaşık 1 dakika. Aynı yalıtım (geçici dizinler, sahte oturumlar); ayrıca alt süreçteki relay'de `detect_local_ip` bir
dosyadan okunur (ağ değişimini taklit eder) ve bekçi/proxy bekleme süreleri kısaltılır. Doğrulananlar:

- IP değişince `advertise` güncellenir ve proxy'ler yeniden kurulur; ağ kaybında ya da aynı IP'ye dönüşte gereksiz churn olmaz.
- Kaydı ya da socket'i silinmiş proxy yeniden doğar (socket adımı Windows'ta atlanır: pipe'ın dosyası yok).
- Takılan izleme döngüsü bekçi tarafından yenilenir.
- Config'teki eş adresi geçersizken eşin kendi isteğinden IP öğrenilir; relay yeniden başlayınca hatırlanan IP kullanılır.
- Bozuk yanıt veren bir eş döngüyü öldürmez.
- Uykudan dönüş (duvar saati sıçraması) algılanır ve geri çekilme sıfırlanır.

Testin bir şey ölçtüğünü görmek için bir onarımı bozdur: `verify_proxies` başına `return`, `learn` başına `return` ya da
`reconcile` içindeki `self.on_wake(gap)` çağrısını `if False:` yap; ilgili adım düşmelidir.

## Kurulum sihirbazı

`peerlink setup` etkileşimlidir. Gerçek config'e dokunmadan denemek için ayrı bir config dosyası ve `--no-start` ver:

```
python3 -m peerlink --config /tmp/deneme.json setup --no-start
```

## Gerçek Claude ile elle

**Alıcıda onay tutma (makbuz yolu).** Alıcı oturumu `claude --settings '{"crossSessionInbound":"hold"}'` ile başlat,
diğer makinedeki bir oturumdan `SendMessage` ile yaz. Gönderen oturumda "mesaj alıcıda tutuluyor" bildirimi çıkmalı.
Alıcıda `crossSessionInbound: refuse` ise `refused`, 5 dakika onaylanmazsa `expired` gelir. İki makinede de `peerlink update`.

**Tek makinede loopback (Windows PowerShell).** Relay kendi kendine eş olur, yalnızca 127.0.0.1; güvenlik duvarı gerekmez.

```powershell
$env:PEERLINK_SECRET = "gecici-test-anahtari-12345"
python -m peerlink up -d --bind 127.0.0.1 --advertise 127.0.0.1 --label winself --peer 127.0.0.1:7437 --interval 2
python -m peerlink who      # "winself/<oturum adı>" proxy'si görünmeli
# oturumda: ListAgents → SendMessage "winself/<oturum adı>" (mesaj o oturumun kendisine döner)
python -m peerlink down
```

Aynı deneme macOS/Linux'ta: `peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote`.
Log'da `delivered to ... from winself/...` görünmeli. `proxy üzerinden teslim edilemedi` görünüyorsa proxy
eşzamanlı çalışmıyor demektir (mesaj iki kez teslim edilir, alıcı ikincisini `dropped` sayar).

## Sahte oturumlarla gidiş-dönüş

Gerçek `~/.claude/sessions` dizinini kullanır; çalışan bir relay varsa 7437 çakışır (`--port` ver) ve sahte oturumlar
eşlere görünür.

```bash
# 1) relay, kendi kendine eş
python3 -m peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote --interval 2 &

# 2) iki sahte oturum (gelen her çerçeveyi scripts/probe.log'a yazar)
python3 scripts/probe_listener.py --name LAN-PROBE &
python3 scripts/probe_listener.py --name LAN-PROBE-2 &
sleep 4

# 3) LAN-PROBE -> remote/LAN-PROBE-2 (proxy) -> relay -> LAN-PROBE-2, sonra cevap
python3 scripts/roundtrip_test.py

# 4) temizlik
kill %1 %2 %3
```

## Protokolü yeniden doğrulama

Claude Code sürümü değişince tel formatını yakalamak için sahte bir peer çalıştırıp ona gerçek bir oturumdan mesaj at:

- macOS/Linux: `python3 scripts/probe_listener.py` (Unix socket dinler)
- Windows: `python scripts\probe_listener_win.py` (named pipe dinler, gelen baytları ve gönderenin pid'ini yazar)

Gelen baytlar `scripts/probe.log` dosyasına düşer; [PROTOCOL.md](PROTOCOL.md) ile karşılaştır.

`scripts/socat_peer.py` uzak socket'i TCP ile tünelleyip sahte peer olarak kaydeder. Tek yönlüdür ve uzak token'ın
elle kopyalanmasını gerektirir; yalnızca karşılaştırma için tutuluyor.
