#!/usr/bin/env bash
# Idempotent setup: venv, pinned packages, DB migrations, first-start limits, strategy book, selftest.
# Safe to run again at any time (OPS runs it after a computer update wipes the venv).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"
SELFTEST=1
for a in "$@"; do [ "$a" = "--no-selftest" ] && SELFTEST=0; done
PY="${PYTHON:-python3}"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "need Python >= 3.10" >&2; exit 1; }
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
[ -f .env ] && chmod 600 .env
mkdir -p runtime court journal reports logs backups
PYTHONPATH="$HERE" .venv/bin/python - <<'PY'
from engine import db, limits, evidence
db.connect()
seeded = limits.seed_if_first_start()
book = evidence.seed_book_if_empty()
print({"db": str(db.db_path()), "limits_seeded_now": seeded,
       "strategy_book": {k: v.get("status") for k, v in book.items()}})
PY
if [ "$SELFTEST" = 1 ]; then PYTHONPATH="$HERE" .venv/bin/python -m engine.cli --as OPS selftest; fi
