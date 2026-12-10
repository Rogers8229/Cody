#!/usr/bin/env bash
# Stop both paper bots. Trade history stays in freqtrade_user_data/*.sqlite.
set -euo pipefail
cd "$(dirname "$0")"
docker compose down
echo "Stopped. Start again with ./paper/start.sh; history is kept."
