# Test

Gerçek Claude oturumu gerekmez. Tüm komutlar repo kökünden.

## Otomatik: makbuz dönüş yolu

```bash
python3 scripts/receipt_test.py        # çıkış kodu 0 = hepsi geçti, ~5 sn
```

Relay, proxy'ler ve iki sahte oturum geçici bir dizinde (`PEERLINK_SESS_DIR`, `PEERLINK_SOCK_DIR`) çalışır; gerçek
`~/.claude/sessions`, `/tmp/cc-socks`, `~/.config/peerlink` ve çalışan relay'e dokunulmaz. Sahte alıcı gerçek Claude'un
makbuz davranışını taklit eder, pid kısıtı dahil. Doğrular: `held`→`delivered`, `denied`, `dropped` (+`dropped_msg_ids`)
makbuzları göndericiye ulaşır; cevap yolu çalışır; teslimatı `from` socket'ini tutan proxy yapar; makbuz olmayan
`control` çerçeveleri iletilmez. Test teslimatı relay'e geri çevirirsen (örn. `hand_over` içinde `if px:` → `if False:`)
pid kısıtı denetiminde ve makbuz beklemede düşmelidir; düşmüyorsa test bir şey ölçmüyordur.

Gerçek Claude ile elle doğrulama: alıcı oturumu `claude --settings '{"crossSessionInbound":"hold"}'` ile başlat,
diğer makinedeki bir oturumdan `SendMessage` ile yaz; gönderen oturumda "mesaj alıcıda tutuluyor" bildirimi çıkmalı.
Alıcı `crossSessionInbound: refuse` ise `refused`, 5 dk onaylanmazsa `expired` gelir. İki makinede de `peerlink update`.

## Elle: iki sahte oturum ve loopback relay

Gidiş-dönüş akışını gözle görmek için. Bu akış gerçek `~/.claude/sessions` ve `/tmp/cc-socks` dizinlerini kullanır;
makinede çalışan bir relay varsa 7437 çakışır (`--port` ver) ve sahte oturumlar eşlere görünür.

```bash
# 1) relay, kendi kendine eş (loopback)
python3 -m peerlink up --secret test --peer 127.0.0.1:7437 --bind 127.0.0.1 --label remote --interval 2 &

# 2) iki sahte oturum (gelen her çerçeveyi scripts/probe.log'a yazar)
python3 scripts/probe_listener.py --name LAN-PROBE &
python3 scripts/probe_listener.py --name LAN-PROBE-2 &
sleep 4

# 3) gidiş-dönüş: LAN-PROBE -> remote/LAN-PROBE-2 (proxy) -> relay -> LAN-PROBE-2, sonra cevap
python3 scripts/roundtrip_test.py

# 4) temizlik
kill %1 %2 %3
python3 -m peerlink clean
```

Beklenen çıktı:

```
LAN-PROBE-2 gördüğü cevap adresi: /tmp/cc-socks/<pid>.sock -> proxy adı: remote/LAN-PROBE
LAN-PROBE aldığı cevabın from adresi: /tmp/cc-socks/<pid>.sock -> proxy adı: remote/LAN-PROBE-2
```

Gerçek oturumla doğrulama: relay çalışırken bir Claude Code oturumunda `ListAgents` çağır,
`remote/LAN-PROBE` satırına `SendMessage` ile yaz, `scripts/probe.log` içinde çerçeveyi gör.

## socat deneyi

`scripts/socat_peer.py`, uzak socket'i TCP ile tünelleyip sahte peer olarak kaydeder. Tek yönlüdür
(cevap yolu yok) ve uzak token'ın elle kopyalanmasını gerektirir; yalnızca karşılaştırma amaçlı tutuluyor.
