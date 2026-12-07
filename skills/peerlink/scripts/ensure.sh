#!/usr/bin/env bash
# Is peerlink installed? If not, install it (command + skill); if it is, run `peerlink doctor`.
#
#   ensure.sh --check   # status only: exit 0 = installed and ready, 2 = installed but has problems, 3 = not installed
#   ensure.sh           # if not installed, install it, then run doctor
#
# Connecting machines (`peerlink setup`) is interactive and asks for the secret; this script doesn't run it, the user does.
# The skill may have been installed on its own (via npx skills add); if the code is missing it is downloaded to ~/.peerlink with bootstrap.sh.
# (On Windows the install is done in PowerShell: see the README "Install" section.)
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
  echo "peerlink: NOT INSTALLED"
  [ $CHECK -eq 1 ] && exit 3
  command -v git >/dev/null && command -v curl >/dev/null && [ -n "$PY" ] \
    || { echo "git, curl and python 3.9+ are required" >&2; exit 1; }
  echo "installing: $BOOTSTRAP -> $DIR"
  curl -fsSL "$BOOTSTRAP" | bash || exit 1
  CLI="$(find_cli)" || { echo "command not found after install" >&2; exit 1; }
else
  echo "peerlink: installed ($CLI)"
fi

$CLI doctor; rc=$?
[ $CHECK -eq 1 ] && { [ $rc -eq 0 ] && exit 0 || exit 2; }
exit $rc
