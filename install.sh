#!/usr/bin/env bash
# peerlink kurulumu (macOS, Linux): `peerlink` komutu ve Claude Code skill'i.
# Makineleri birbirine bağlamak ayrı bir adım: kurulumdan sonra `peerlink setup`.
#
#   ./install.sh              # kur (tekrar çalıştırmak güvenli: komutu, skill'i ve PATH'i onarır)
#   ./install.sh --no-start   # config tamamsa bile relay'i yeniden başlatma
#
# Bağımlılık yok: pipx varsa onunla, yoksa bu klasöre işaret eden küçük bir sarmalayıcıyla kurar.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BIN="$HOME/.local/bin"
CFG="$HOME/.config/peerlink/config.json"
SKILL_DST="$HOME/.claude/skills/peerlink"

START=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "bilinmeyen argüman: $1" >&2; exit 2 ;;
  esac
done

# 1) Komut
mkdir -p "$BIN"
if command -v pipx >/dev/null 2>&1; then
  pipx install --force "$HERE" >/dev/null 2>&1 && echo "komut:  pipx ile kuruldu ($(command -v peerlink || echo "$BIN/peerlink"))"
else
  cat > "$BIN/peerlink" <<EOF
#!/usr/bin/env bash
exec python3 "$HERE/peerlink/relay.py" "\$@"
EOF
  chmod +x "$BIN/peerlink"
  echo "komut:  $BIN/peerlink"
fi
case ":$PATH:" in
  *":$BIN:"*) ;;
  *)
    # ~/.local/bin PATH'te değil: önce PATH'teki yazılabilir bir dizine bağla (Homebrew vb.), olmazsa rc dosyalarına ekle
    LINKED=""
    for d in /opt/homebrew/bin /usr/local/bin "$HOME/bin"; do
      case ":$PATH:" in *":$d:"*) [ -d "$d" ] && [ -w "$d" ] && { ln -sfn "$BIN/peerlink" "$d/peerlink"; LINKED="$d"; break; } ;; esac
    done
    if [ -n "$LINKED" ]; then
      echo "path:   $LINKED/peerlink -> $BIN/peerlink"
    else
      LINE='export PATH="$HOME/.local/bin:$PATH"  # peerlink'
      ADDED=""
      for rc in "$HOME/.zshrc" "$HOME/.bash_profile" "$HOME/.bashrc" "$HOME/.profile"; do
        if ! grep -qs '\.local/bin' "$rc"; then printf '\n%s\n' "$LINE" >> "$rc"; ADDED="$ADDED $(basename "$rc")"; fi
      done
      echo "path:   $BIN PATH'e eklendi${ADDED:+ ($ADDED)}; yeni bir terminal aç (ya da: export PATH=\"$BIN:\$PATH\")"
    fi
    export PATH="$BIN:$PATH"
    ;;
esac

# 2) Skill
mkdir -p "$HOME/.claude/skills"
if [ -d "$SKILL_DST" ] && [ ! -L "$SKILL_DST" ] && grep -q '^name: peerlink' "$SKILL_DST/SKILL.md" 2>/dev/null; then
  rm -rf "$SKILL_DST"  # `npx skills add` ile kopyalanmış eski sürüm: repo'daki canlı sürüme bağla
fi
if [ -L "$SKILL_DST" ] || [ ! -e "$SKILL_DST" ]; then
  ln -sfn "$HERE/skills/peerlink" "$SKILL_DST"
  echo "skill:  $SKILL_DST"
else
  echo "skill:  $SKILL_DST zaten var ve peerlink değil; elle birleştir" >&2
fi

# 3) Eşleştirme yapılmışsa (güncelleme) relay'i yeniden başlat, yapılmamışsa sonraki adımı söyle
PL="$BIN/peerlink"
echo
if [ "$START" = 1 ] && [ -f "$CFG" ] && python3 - "$CFG" <<'PY'
import json, sys
c = json.load(open(sys.argv[1], encoding="utf-8-sig"))
sys.exit(0 if c.get("secret") and c.get("peers") else 1)
PY
then
  "$PL" restart || true
  echo
  "$PL" doctor || true
else
  echo "kurulum tamam. Sonraki adım, bu makineyi diğerine bağla:"
  echo
  echo "    peerlink setup"
fi
