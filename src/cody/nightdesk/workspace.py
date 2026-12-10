"""NIGHT_DESK: the one shared folder.

    NIGHT_DESK/
      LOTS/        new tokens the SCOUT pinged
      TRACES/      wallet evidence from GUARD, WHALE and PULSE
      GRAVEYARD/   every killed deployer
      TICKETS/     approved entries
      VAULT_LOG/   locked profit
      PLAYBOOK/    the morning report, alerts, halts and restarts

Three rules from the prompt are enforced here, not hoped for:

* Timestamped files. Every file name starts with the decision's UTC time.
* Never overwrite an earlier decision. Files are opened in exclusive-create
  mode, so writing over an existing file raises instead of replacing it.
* Never store keys, seeds or one-time codes. Every payload is scanned before
  it is written; anything that looks like a secret refuses the write.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

FOLDERS = ("LOTS", "TRACES", "GRAVEYARD", "TICKETS", "VAULT_LOG", "PLAYBOOK")


class SecretRefused(ValueError):
    """A payload looked like a key, seed phrase or one-time code."""


class OverwriteRefused(FileExistsError):
    """Something tried to replace an earlier decision."""


_SECRET_KEY = re.compile(
    r"(private|secret|mnemonic|seed_?phrase|^seed$|passphrase|password|"
    r"one_?time|otp|2fa|api_?key|keypair)", re.I)
_BASE58_LONG = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{64,}\b")
_HEX_LONG = re.compile(r"\b(0x)?[0-9a-fA-F]{64,}\b")
_WORDS = re.compile(r"^(?:[a-z]{3,8}\s+){11,23}[a-z]{3,8}$")
_OTP = re.compile(r"\b(code|otp|2fa|verification)\D{0,12}\d{6,8}\b", re.I)


def find_secret(obj: Any, path: str = "") -> str | None:
    """Return a description of the first secret-looking thing, else None."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _SECRET_KEY.search(str(k)):
                return f"{path}/{k}: key name looks like a secret"
            hit = find_secret(v, f"{path}/{k}")
            if hit:
                return hit
        return None
    if isinstance(obj, (list, tuple)):
        if (len(obj) == 64 and all(isinstance(x, int) and 0 <= x <= 255
                                   for x in obj)):
            return f"{path}: 64-byte array looks like a keypair file"
        for i, v in enumerate(obj):
            hit = find_secret(v, f"{path}[{i}]")
            if hit:
                return hit
        return None
    if isinstance(obj, str):
        if _BASE58_LONG.search(obj):
            return f"{path}: long base58 string looks like a private key"
        if _HEX_LONG.search(obj):
            return f"{path}: long hex string looks like a private key"
        if _WORDS.match(obj.strip()):
            return f"{path}: 12-24 word string looks like a seed phrase"
        if _OTP.search(obj):
            return f"{path}: looks like a one-time code"
        for name, val in os.environ.items():
            if (val and len(val) >= 16 and val in obj
                    and any(t in name.upper() for t in ("KEY", "SECRET", "SEED",
                                                        "TOKEN", "MNEMONIC"))):
                return f"{path}: contains the value of ${name}"
    return None


@dataclass
class Workspace:
    root: Path
    epoch: datetime                     # wall-clock time of sim ts 0
    _seq: int = 0
    written: list[Path] = field(default_factory=list)

    @classmethod
    def open(cls, root: str | Path, session_start_utc: str) -> "Workspace":
        root = Path(root)
        for f in FOLDERS:
            (root / f).mkdir(parents=True, exist_ok=True)
        epoch = datetime.fromisoformat(session_start_utc.replace("Z", "+00:00"))
        ws = cls(root=root, epoch=epoch)
        # continue numbering after whatever is already there
        for f in FOLDERS:
            for p in (root / f).iterdir():
                head = p.name.split("_")
                if len(head) > 1 and head[1].isdigit():
                    ws._seq = max(ws._seq, int(head[1]))
        return ws

    def stamp(self, ts: float) -> str:
        return (self.epoch + timedelta(seconds=ts)).strftime("%Y%m%dT%H%M%SZ")

    def iso(self, ts: float) -> str:
        return (self.epoch + timedelta(seconds=ts)).isoformat().replace(
            "+00:00", "Z")

    def _path(self, folder: str, ts: float, kind: str, ext: str) -> Path:
        if folder not in FOLDERS:
            raise ValueError(f"unknown folder {folder}")
        self._seq += 1
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", kind.replace("$", ""))
        return self.root / folder / f"{self.stamp(ts)}_{self._seq:07d}_{safe}.{ext}"

    def _write(self, path: Path, text: str) -> Path:
        try:
            with open(path, "x", encoding="utf-8") as fh:
                fh.write(text)
        except FileExistsError as exc:
            raise OverwriteRefused(f"refusing to overwrite {path}") from exc
        self.written.append(path)
        return path

    def record(self, folder: str, ts: float, kind: str, author: str,
               payload: dict[str, Any], reviewer: str | None = None) -> Path:
        """Write one decision. `reviewer`, when given, must not be the author:
        no agent may grade its own work."""
        if reviewer is not None and reviewer == author:
            raise PermissionError(f"{author} may not review its own work")
        doc = {"time": self.iso(ts), "sim_ts": ts, "author": author,
               "reviewer": reviewer, "kind": kind, **payload}
        hit = find_secret(doc)
        if hit:
            raise SecretRefused(hit)
        return self._write(self._path(folder, ts, kind, "json"),
                           json.dumps(doc, indent=2, default=str))

    def note(self, folder: str, ts: float, kind: str, text: str) -> Path:
        hit = find_secret(text)
        if hit:
            raise SecretRefused(hit)
        return self._write(self._path(folder, ts, kind, "md"), text)

    # ------------------------------------------------------------------
    def load(self, folder: str) -> list[dict[str, Any]]:
        out = []
        for p in sorted((self.root / folder).glob("*.json")):
            out.append(json.loads(p.read_text()))
        return out

    def graveyard(self) -> set[str]:
        return {d["deployer"] for d in self.load("GRAVEYARD") if "deployer" in d}

    def halted(self) -> dict[str, Any] | None:
        """The latest HALT, unless an operator RESTART was written after it.
        Order is the file sequence number, which only ever grows."""
        last = None
        for p in sorted((self.root / "PLAYBOOK").glob("*.json"),
                        key=lambda p: int(p.name.split("_")[1])):
            d = json.loads(p.read_text())
            if d.get("kind") in ("halt", "restart"):
                last = d
        return last if last and last["kind"] == "halt" else None
