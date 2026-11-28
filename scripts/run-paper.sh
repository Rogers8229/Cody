#!/usr/bin/env bash
# Run the paper desk forever: restart it if it stops, keep the Mac awake.
# Usage: scripts/run-paper.sh            (reads settings from .env)
set -u
cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  echo "No .env file. Run: cp .env.example .env  and put your RPC key in it." >&2
  exit 1
fi
set -a; . ./.env; set +a
if [ -z "${SOLANA_RPC_URL:-}" ] || [[ "$SOLANA_RPC_URL" == *YOUR_KEY* ]]; then
  echo "SOLANA_RPC_URL is not set in .env" >&2
  exit 1
fi

PY=python3
if [ ! -x .venv/bin/python ]; then
  echo "First run: creating .venv and installing requirements"
  "$PY" -m venv .venv && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
PY=.venv/bin/python

KEEPAWAKE=()
if [ "$(uname)" = "Darwin" ] && command -v caffeinate >/dev/null; then
  KEEPAWAKE=(caffeinate -i)   # stop the Mac sleeping while the desk runs
fi

OUT="${CODY_OUT:-paper}"
mkdir -p "$OUT"
while true; do
  echo "$(date -u '+%Y-%m-%d %H:%M') starting paper desk" >> "$OUT/runner.log"
  PYTHONPATH=src ${KEEPAWAKE[@]+"${KEEPAWAKE[@]}"} "$PY" -m cody paper \
    --rules "${CODY_RULES:-config/desk.yaml}" \
    --tick "${CODY_TICK:-5}" --out "$OUT" >> "$OUT/console.log" 2>&1
  echo "$(date -u '+%Y-%m-%d %H:%M') desk exited ($?), restarting in 30s" >> "$OUT/runner.log"
  sleep 30
done
