"""Deploy integrity. OPS records the release's file hashes at deploy (`desk integrity record`); the kill switch
re-checks them every minute. Any change outside a deploy = hard kill + incident. Bots share this computer and can
edit files; a "helpful" fix is still a change.

A release zip carries RELEASE_MANIFEST.json (built by scripts/release.sh). `record` refuses to bless files that
differ from that manifest, so a Bot cannot edit code and then re-record it as a deploy without the release changing.
Every record also messages the owner on Telegram with the code hash.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db
from .util import code_root, home, iso, now, sha256_bytes

WATCHED_GLOBS = ["engine/*.py", "schemas/*.json", "config/desk.yaml", "bootstrap.sh", "bin/desk",
                 "requirements.txt", "data/SOURCES.md", "data/evidence_laneA_*.json", "scripts/*.sh",
                 "scripts/*.py", "CONSTITUTION.md", "grokbot/bots/*.md", "grokbot/rooms/*.md"]


def current_hashes(root: Path | None = None) -> dict[str, str]:
    root = root or code_root()
    out = {}
    for pat in WATCHED_GLOBS:
        for p in sorted(root.glob(pat)):
            if p.is_file():
                out[str(p.relative_to(root))] = sha256_bytes(p.read_bytes())
    return out


def code_hash(hashes: dict[str, str]) -> str:
    return sha256_bytes("".join(f"{k}:{v}\n" for k, v in sorted(hashes.items())).encode())[:12]


def manifest_path() -> Path:
    return home() / "manifest.json"


def release_manifest() -> dict | None:
    p = code_root() / "RELEASE_MANIFEST.json"
    return json.loads(p.read_text()) if p.exists() else None


def record(actor: str) -> dict:
    from . import RELEASE
    cur = current_hashes()
    rel = release_manifest()
    if rel is not None:
        diff = sorted(k for k in set(cur) | set(rel["files"]) if cur.get(k) != rel["files"].get(k))
        if diff:
            return {"ok": False, "error": "files differ from RELEASE_MANIFEST.json; refusing to record",
                    "files": diff[:20]}
        source = f"release manifest {rel.get('release')}"
    else:
        source = "working tree (no RELEASE_MANIFEST.json: dev checkout)"
    m = {"release": RELEASE, "recorded_at": iso(now()), "actor": actor, "source": source, "files": cur,
         "code_hash": code_hash(cur)}
    manifest_path().write_text(json.dumps(m, indent=1, sort_keys=True))
    db.insert("deploys", {"release": RELEASE, "code_hash": m["code_hash"], "actor": actor, "ts": m["recorded_at"]})
    db.set_state("integrity_ok", True)
    try:
        from . import alerts
        alerts.alert("deploy", f"Deploy recorded {RELEASE} code {m['code_hash']} by {actor} ({source})")
    except Exception:
        pass
    return {"ok": True, "release": RELEASE, "code_hash": m["code_hash"], "files": len(cur), "source": source}


def check() -> dict:
    p = manifest_path()
    if not p.exists():
        return {"ok": False, "recorded": False, "error": "no deploy manifest: run `desk integrity record` (OPS)",
                "changed": []}
    m = json.loads(p.read_text())
    cur = current_hashes()
    changed = sorted(k for k in set(cur) | set(m["files"]) if cur.get(k) != m["files"].get(k))
    return {"ok": not changed, "recorded": True, "release": m.get("release"), "code_hash": m.get("code_hash"),
            "changed": changed}


def current_code_hash() -> str:
    p = manifest_path()
    if p.exists():
        return json.loads(p.read_text()).get("code_hash", "?")
    return code_hash(current_hashes()) + "*"
