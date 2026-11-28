#!/usr/bin/env bash
# Start the paper desk at login on a Mac, and keep it running.
# Undo with: scripts/install-mac.sh --remove
set -eu
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.cody.paperdesk"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ "${1:-}" = "--remove" ]; then
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed. The paper desk will no longer start at login."
  exit 0
fi
[ -f "$REPO/.env" ] || { echo "Create .env first: cp .env.example .env"; exit 1; }
chmod +x "$REPO/scripts/run-paper.sh"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>$REPO/scripts/run-paper.sh</string>
  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$REPO/paper/launchd.log</string>
  <key>StandardErrorPath</key><string>$REPO/paper/launchd.log</string>
</dict></plist>
PL
mkdir -p "$REPO/paper"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Installed. The paper desk is running and will start again at every login."
echo "Check on it any time:  cd $REPO && PYTHONPATH=src python3 -m cody paper-status"
