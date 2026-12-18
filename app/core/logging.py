"""Logging with a redaction filter: passwords, tokens, cookies and signed URLs never reach logs."""
from __future__ import annotations

import logging
import re

_PATTERNS = [
    (re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie)(\"?\s*[:=]\s*\"?)([^\s\",;&]+)"), r"\1\2<redacted>"),
    (re.compile(r"(?i)(laksh_(?:session|csrf)=)[^;\s]+"), r"\1<redacted>"),
    (re.compile(r"(?i)([?&]token=)[^&\s]+"), r"\1<redacted>"),
    (re.compile(r"sb_secret_[A-Za-z0-9_\-]+"), "sb_secret_<redacted>"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"), "<jwt-redacted>"),
]


def redact(text: str) -> str:
    for pat, rep in _PATTERNS:
        text = pat.sub(rep, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        record.msg = redact(msg)
        record.args = ()
        return True


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(RedactingFilter())
    root.handlers = [handler]
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
