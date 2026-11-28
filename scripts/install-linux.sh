#!/usr/bin/env bash
# Start the paper desk on boot on a Linux server (systemd user service).
# Undo with: scripts/install-linux.sh --remove
set -eu
REPO="$(cd "$(dirname "$0")/.." && pwd)"
UNIT="$HOME/.config/systemd/user/cody-paper.service"
if [ "${1:-}" = "--remove" ]; then
  systemctl --user disable --now cody-paper 2>/dev/null || true
  rm -f "$UNIT"; systemctl --user daemon-reload
  echo "Removed."; exit 0
fi
[ -f "$REPO/.env" ] || { echo "Create .env first: cp .env.example .env"; exit 1; }
chmod +x "$REPO/scripts/run-paper.sh"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<U
[Unit]
Description=Cody paper desk
After=network-online.target

[Service]
WorkingDirectory=$REPO
ExecStart=/bin/bash $REPO/scripts/run-paper.sh
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
U
systemctl --user daemon-reload
systemctl --user enable --now cody-paper
loginctl enable-linger "$USER" 2>/dev/null || echo "note: run 'sudo loginctl enable-linger $USER' so it runs while logged out"
echo "Installed. Check: PYTHONPATH=src python3 -m cody paper-status"
