#!/usr/bin/env bash
set -euo pipefail
REPO="${PEERLINK_REPO:-https://github.com/mehmetraufoguz/peerlink.git}"
DIR="${PEERLINK_DIR:-$HOME/.peerlink}"

command -v git >/dev/null 2>&1 || { echo "git is required" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "python3 (3.9+) is required" >&2; exit 1; }

if [ -d "$DIR/.git" ]; then
  echo "updating: $DIR"; git -C "$DIR" pull -q --ff-only
else
  echo "downloading: $REPO -> $DIR"; git clone -q "$REPO" "$DIR"
fi
exec bash "$DIR/install.sh" "$@"
