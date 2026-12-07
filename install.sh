#!/usr/bin/env bash
# peerlink install (macOS, Linux): the `peerlink` command and the Claude Code skill.
# Connecting machines to each other is a separate step: after installing, run `peerlink setup`.
#
#   ./install.sh              # install (safe to re-run: repairs the command, the skill and PATH)
#   ./install.sh --no-start   # don't restart the relay even if the config is complete
#
# No dependencies: uses pipx if available, otherwise installs a small wrapper pointing at this folder.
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
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# 1) Komut
mkdir -p "$BIN"
if command -v pipx >/dev/null 2>&1; then
  pipx install --force "$HERE" >/dev/null 2>&1 && echo "command: installed with pipx ($(command -v peerlink || echo "$BIN/peerlink"))"
else
  cat > "$BIN/peerlink" <<EOF
#!/usr/bin/env bash
exec python3 "$HERE/peerlink/relay.py" "\$@"
EOF
  chmod +x "$BIN/peerlink"
  echo "command: $BIN/peerlink"
fi
case ":$PATH:" in
  *":$BIN:"*) ;;
  *)
    # ~/.local/bin is not on PATH: first link into a writable directory that is on PATH (Homebrew etc.), otherwise add it to the rc files
    LINKED=""
    for d in /opt/homebrew/bin /usr/local/bin "$HOME/bin"; do
      case ":$PATH:" in *":$d:"*) [ -d "$d" ] && [ -w "$d" ] && { ln -sfn "$BIN/peerlink" "$d/peerlink"; LINKED="$d"; break; } ;; esac
    done
    if [ -n "$LINKED" ]; then
      echo "path:    $LINKED/peerlink -> $BIN/peerlink"
    else
      LINE='export PATH="$HOME/.local/bin:$PATH"  # peerlink'
      ADDED=""
      for rc in "$HOME/.zshrc" "$HOME/.bash_profile" "$HOME/.bashrc" "$HOME/.profile"; do
        if ! grep -qs '\.local/bin' "$rc"; then printf '\n%s\n' "$LINE" >> "$rc"; ADDED="$ADDED $(basename "$rc")"; fi
      done
      echo "path:    $BIN added to PATH${ADDED:+ ($ADDED)}; open a new terminal (or: export PATH=\"$BIN:\$PATH\")"
    fi
    export PATH="$BIN:$PATH"
    ;;
esac

# 2) Skill
mkdir -p "$HOME/.claude/skills"
if [ -d "$SKILL_DST" ] && [ ! -L "$SKILL_DST" ] && grep -q '^name: peerlink' "$SKILL_DST/SKILL.md" 2>/dev/null; then
  rm -rf "$SKILL_DST"  # an older copy made by `npx skills add`: link it to the live version in the repo
fi
if [ -L "$SKILL_DST" ] || [ ! -e "$SKILL_DST" ]; then
  ln -sfn "$HERE/skills/peerlink" "$SKILL_DST"
  echo "skill:   $SKILL_DST"
else
  echo "skill:   $SKILL_DST already exists and is not peerlink; merge it by hand" >&2
fi

# 3) If the machine is already paired (an update) restart the relay, otherwise print the next step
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
  echo "install complete. Next step, connect this machine to the other one:"
  echo
  echo "    peerlink setup"
fi
