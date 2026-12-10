#!/usr/bin/env bash
# Cody paper trading: test first, then trade with pretend money.
#
#   ./paper/start.sh                  first run: test both strategies on the
#                                     last 30 days of Kraken prices, then start
#                                     both paper bots. Later runs just (re)start
#                                     them. Keeps your password and history.
#   ./paper/start.sh --backtest-only  re-test on the newest prices at any time.
#                                     Running bots are not touched.
set -euo pipefail
cd "$(dirname "$0")"

backtest_only=false
[ "${1:-}" = "--backtest-only" ] && backtest_only=true

if ! command -v docker >/dev/null; then
  echo "Docker is not installed. Get Docker Desktop: https://www.docker.com/products/docker-desktop/"
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "Docker is installed but not running. Start Docker Desktop, then run this again."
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
docker compose build

if $backtest_only || [ ! -f ../freqtrade_user_data/backtest_results/.last_result.json ]; then
  cat <<MSG

Step 1 of 2: test both strategies on recent Kraken prices before any paper trading.
Kraken only hands out its price history trade by trade, so the first download
takes roughly 10-20 minutes. Later tests only fetch what is new.

MSG
  docker compose run --rm --no-deps gambler download-data \
    --config /freqtrade/user_data/config.paper.json \
    --timeframes 5m --days 30 --dl-trades
  docker compose run --rm --no-deps gambler backtesting \
    --config /freqtrade/user_data/config.paper.json \
    --strategy-list CodyGambler CodyGamblerTA --timeframe 5m --cache none
  echo
  echo "Test done: the STRATEGY SUMMARY table above compares the two strategies."
  echo "Read 'Tot Profit' and 'Drawdown'. Fees (0.40% a side) are included."
  $backtest_only && exit 0
  echo
  echo "Step 2 of 2: paper trading. Pretend money, so a losing test costs nothing here;"
  echo "it shows whether live prices agree with the test."
fi

# Bots from the previous version of this package used these names and ports.
for old in cody-paper-defaults cody-paper-winner; do
  if docker container inspect "$old" >/dev/null 2>&1; then
    docker rm -f "$old" >/dev/null && echo "Removed old bot $old."
  fi
done
docker compose up -d --remove-orphans

pw=$(grep '^FREQTRADE__API_SERVER__PASSWORD=' .env | cut -d= -f2-)
cat <<MSG

Paper trading is running (dry run: pretend money, real Kraken prices).

  Gambler            http://127.0.0.1:8080
  Gambler + TA-Lib   http://127.0.0.1:8081
  Log in with        username: cody   password: $pw

Each bot loads a day of candles first, then checks every 5 minutes.

  Scoreboard:   python3 paper/report.py
  Re-test:      ./paper/start.sh --backtest-only
  Watch logs:   docker compose -f paper/docker-compose.yml logs -f
  Stop:         ./paper/stop.sh
MSG
