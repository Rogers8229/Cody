#!/usr/bin/env bash
# Build dist/meme-desk-<tag>.zip with RELEASE_MANIFEST.json (file hashes OPS verifies at deploy).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE"
TAG="v$(PYTHONPATH="$HERE" .venv/bin/python -c 'import engine; print(engine.VERSION)')"
PYTHONPATH="$HERE" .venv/bin/python - "$TAG" <<'PY'
import json, sys
from engine import integrity
h = integrity.current_hashes()
json.dump({"release": sys.argv[1], "files": h, "code_hash": integrity.code_hash(h)},
          open("RELEASE_MANIFEST.json", "w"), indent=1, sort_keys=True)
print("manifest", sys.argv[1], integrity.code_hash(h), len(h), "files")
PY
mkdir -p dist
rm -f "dist/meme-desk-$TAG.zip"
git ls-files -z | xargs -0 zip -q "dist/meme-desk-$TAG.zip"
zip -q "dist/meme-desk-$TAG.zip" RELEASE_MANIFEST.json
rm -f RELEASE_MANIFEST.json
echo "dist/meme-desk-$TAG.zip"
