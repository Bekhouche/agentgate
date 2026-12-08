"""Append-only JSONL audit log. Each record holds the hash of the previous one,
so editing or deleting a past line breaks the chain and `verify` finds it."""
import hashlib
import json
import threading
import time
from pathlib import Path

GENESIS = "0" * 64


def _digest(rec):
    return hashlib.sha256(json.dumps(rec, sort_keys=True, default=str).encode()).hexdigest()


class AuditLog:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._prev = GENESIS
        if self.path.exists():
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if lines:
                self._prev = json.loads(lines[-1])["hash"]

    def append(self, **record):
        with self._lock:
            rec = {**record, "ts": time.time(), "prev": self._prev}
            rec["hash"] = _digest(rec)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            self._prev = rec["hash"]
            return rec


def verify(path):
    """Return (ok, number of records, first bad line number or None)."""
    prev = GENESIS
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines, 1):
        rec = json.loads(line)
        h = rec.pop("hash")
        if rec["prev"] != prev or _digest(rec) != h:
            return False, len(lines), i
        prev = h
    return True, len(lines), None
