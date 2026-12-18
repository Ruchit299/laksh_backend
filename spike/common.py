"""Shared helpers for the Phase 0 spike.

Secrets come only from environment variables (loaded from backend/.env).
Everything printed or saved goes through redact() so secret values never reach
terminal output, logs or result files.
"""
import json
import os
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

RESULTS_DIR = ROOT / "spike" / "results"
TMP_DIR = ROOT / "spike" / "tmp"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)

_SENSITIVE = (
    "DB_PASSWORD",
    "DB_USERNAME",
    "DB_HOST",
    "SUPABASE_SECRET_KEY",
    "SUPABASE_PUBLISHABLE_KEY",
)


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def redact(text) -> str:
    s = str(text)
    for k in _SENSITIVE:
        v = os.getenv(k)
        if v and len(v) >= 4:
            s = s.replace(v, f"<{k}>")
    return s


class Results:
    def __init__(self, name: str):
        self.name = name
        self.rows = []

    def add(self, test: str, status: str, detail: str = "", **extra):
        row = {"test": test, "status": status, "detail": redact(detail)}
        row.update({k: (redact(v) if isinstance(v, str) else v) for k, v in extra.items()})
        self.rows.append(row)
        print(f"[{status:7}] {test}: {row['detail']}")

    def save(self):
        path = RESULTS_DIR / f"{self.name}.json"
        path.write_text(json.dumps(self.rows, indent=2, default=str), encoding="utf-8")
        counts = {}
        for r in self.rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"\nSummary {self.name}: {counts}  -> {path.name}")


def timed(fn, *a, **kw):
    t = time.perf_counter()
    try:
        out = fn(*a, **kw)
        return out, time.perf_counter() - t, None
    except Exception as e:  # noqa: BLE001
        return None, time.perf_counter() - t, e


def describe_exc(e: Exception) -> str:
    """Class name plus safe attributes (status/code), message redacted."""
    parts = [type(e).__name__]
    for attr in ("status", "code", "status_code"):
        if hasattr(e, attr):
            parts.append(f"{attr}={getattr(e, attr)}")
    msg = redact(str(e))
    if msg:
        parts.append(msg[:200])
    return " | ".join(parts)
