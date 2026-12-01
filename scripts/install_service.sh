#!/usr/bin/env bash
# Install the hub as an enabled systemd user service that survives reboots.
#   scripts/install_service.sh            install / update and (re)start
#   scripts/install_service.sh --remove   stop, disable and remove the unit (lingering is left on)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
REPO="$(pwd)"
UNIT=tv-lyric-visualizer.service
DEST="$HOME/.config/systemd/user/$UNIT"
if [ "${1:-}" = "--remove" ]; then
  systemctl --user disable --now "$UNIT" || true
  rm -f "$DEST"
  systemctl --user daemon-reload
  echo "removed $UNIT"
  exit 0
fi
mkdir -p "$(dirname "$DEST")"
sed "s#@REPO@#$REPO#g" "deploy/systemd/$UNIT" > "$DEST.tmp"
install -m 0644 "$DEST.tmp" "$DEST"
rm -f "$DEST.tmp"
systemctl --user daemon-reload
systemctl --user enable "$UNIT"
systemctl --user restart "$UNIT"
# keep the user manager (and so the hub) running without a login, and start it at boot
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
  sudo -n loginctl enable-linger "$USER" 2>/dev/null || loginctl enable-linger "$USER" \
    || echo "could not enable lingering; run: sudo loginctl enable-linger $USER" >&2
fi
systemctl --user --no-pager status "$UNIT" | head -5
