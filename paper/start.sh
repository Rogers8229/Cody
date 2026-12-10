#!/usr/bin/env bash
# Start both Cody paper-trading bots. Safe to run again: it keeps your
# dashboard password and your paper trade history.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v docker >/dev/null; then
  echo "Docker is not installed. Get Docker Desktop: https://www.docker.com/products/docker-desktop/"
  exit 1
fi

if [ ! -f .env ]; then
  rand() { python3 -c "import secrets; print(secrets.token_urlsafe($1))" 2>/dev/null \
           || openssl rand -base64 "$1" | tr -d '/+=\n'; }
  cat > .env <<ENV
# Created by paper/start.sh. Keep this file private; it is git-ignored.
FREQTRADE__API_SERVER__PASSWORD=$(rand 18)
FREQTRADE__API_SERVER__JWT_SECRET_KEY=$(rand 32)
FREQTRADE__API_SERVER__WS_TOKEN=$(rand 24)

# Optional: trade alerts on your phone through Telegram. Create a bot with
# @BotFather, get your chat id from @userinfobot, fill these in, uncomment,
# and run ./paper/start.sh again.
# FREQTRADE__TELEGRAM__ENABLED=true
# FREQTRADE__TELEGRAM__TOKEN=
# FREQTRADE__TELEGRAM__CHAT_ID=
ENV
  chmod 600 .env
  echo "Created paper/.env with a new dashboard password."
fi

mkdir -p ../freqtrade_user_data/logs
docker compose up -d --build

pw=$(grep '^FREQTRADE__API_SERVER__PASSWORD=' .env | cut -d= -f2-)
cat <<MSG

Paper trading is running (dry run: pretend money, real Kraken prices).

  Default settings   http://127.0.0.1:8080
  Sweep winner       http://127.0.0.1:8081
  Log in with        username: cody   password: $pw

The bots need about 5 minutes to load 24 hours of candles before they can
trade. Expect a handful of trades a day.

  Compare the two:   python3 paper/report.py
  Watch the logs:    docker compose -f paper/docker-compose.yml logs -f
  Stop:              ./paper/stop.sh
MSG
