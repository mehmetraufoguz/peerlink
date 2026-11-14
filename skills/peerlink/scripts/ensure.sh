#!/usr/bin/env bash
# peerlink kurulu mu? Değilse kur (komut + skill); kuruluysa `peerlink doctor` çalıştır.
#
#   ensure.sh --check   # yalnızca durum: çıkış 0 = kurulu ve hazır, 2 = kurulu ama sorunlu, 3 = kurulu değil
#   ensure.sh           # kurulu değilse kur, sonra doctor
#
# Makineleri bağlamak (`peerlink setup`) etkileşimlidir ve anahtar sorar; bu betik onu çalıştırmaz, kullanıcı çalıştırır.
# Skill tek başına (npx skills add ile) kurulmuş olabilir; kod yoksa bootstrap.sh ile ~/.peerlink altına indirilir.
# (Windows'ta kurulum PowerShell'dedir: README "Kurulum" bölümü.)
set -uo pipefail
BOOTSTRAP="${PEERLINK_BOOTSTRAP:-https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.sh}"
DIR="${PEERLINK_DIR:-$HOME/.peerlink}"
CHECK=0; [ "${1:-}" = "--check" ] && CHECK=1

PY="$(command -v python3 || command -v python || true)"

find_cli() {
  if command -v peerlink >/dev/null 2>&1; then echo "peerlink"; return; fi
  if [ -x "$HOME/.local/bin/peerlink" ]; then echo "$HOME/.local/bin/peerlink"; return; fi
  for d in "$DIR" "$HOME/Documents/GitHub/peerlink"; do
    [ -f "$d/peerlink/relay.py" ] && [ -n "$PY" ] && { echo "$PY $d/peerlink/relay.py"; return; }
  done
  return 1
}

CLI="$(find_cli)" || CLI=""
if [ -z "$CLI" ]; then
  echo "peerlink: KURULU DEĞİL"
  [ $CHECK -eq 1 ] && exit 3
  command -v git >/dev/null && command -v curl >/dev/null && [ -n "$PY" ] \
    || { echo "git, curl ve python 3.9+ gerekli" >&2; exit 1; }
  echo "kuruluyor: $BOOTSTRAP -> $DIR"
  curl -fsSL "$BOOTSTRAP" | bash || exit 1
  CLI="$(find_cli)" || { echo "kurulum sonrası komut bulunamadı" >&2; exit 1; }
else
  echo "peerlink: kurulu ($CLI)"
fi

$CLI doctor; rc=$?
[ $CHECK -eq 1 ] && { [ $rc -eq 0 ] && exit 0 || exit 2; }
exit $rc
