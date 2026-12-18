"""Value parsing for result entry and Excel import (pure; no database).

Time notation on the Laksh sheets: "0:07:37" means 7.37 seconds — the three groups are read as
minutes : seconds : hundredths (the operators type stopwatch readings into Excel time cells).
Accepted time forms: "7.37", "0:07:37", "0:07.37", "1:02.5", Excel time/timedelta values, numbers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from app.core.errors import AppError

STATUSES = {"OK", "FOUL", "DNS", "DNF", "DQ", "CLEARED"}
MAX_DECIMALS = 3


@dataclass(frozen=True)
class ParsedValue:
    value_num: Decimal | None
    value_grade: str | None
    status: str


def _clean(raw) -> str:
    return re.sub(r"\s+", " ", str(raw).replace("\xa0", " ").replace("​", "")).strip()


def _check_decimals(d: Decimal, code: str = "VALUE_OUT_OF_RANGE") -> Decimal:
    if not d.is_finite():
        raise AppError(code, "Value is not a number")
    exp = d.normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < -MAX_DECIMALS:
        raise AppError(code, f"At most {MAX_DECIMALS} decimals are allowed")
    return d


def _hms_to_seconds(a: int, b: int, c: int) -> Decimal:
    """a:b:c read as minutes:seconds:hundredths."""
    if b >= 60 or c >= 100:
        raise AppError("INVALID_TIME_FORMAT", "Time groups out of range (expected m:ss:cc)")
    return Decimal(a) * 60 + Decimal(b) + Decimal(c) / 100


def parse_time(raw) -> Decimal:
    if raw is None:
        raise AppError("INVALID_TIME_FORMAT", "Time is empty")
    if isinstance(raw, bool):
        raise AppError("INVALID_TIME_FORMAT", "Invalid time")
    if isinstance(raw, datetime):
        raw = raw.time()
    if isinstance(raw, time):
        return _check_decimals(_hms_to_seconds(raw.hour, raw.minute, raw.second), "INVALID_TIME_FORMAT")
    if isinstance(raw, timedelta):
        total = int(round(raw.total_seconds()))
        return _check_decimals(_hms_to_seconds(total // 3600, (total % 3600) // 60, total % 60), "INVALID_TIME_FORMAT")
    if isinstance(raw, (int, float, Decimal)):
        try:
            d = Decimal(str(raw))
        except InvalidOperation:
            raise AppError("INVALID_TIME_FORMAT", "Invalid time") from None
        if d < 0:
            raise AppError("VALUE_OUT_OF_RANGE", "Time cannot be negative")
        return _check_decimals(d, "INVALID_TIME_FORMAT")
    s = _clean(raw).replace(",", ".")
    if not s:
        raise AppError("INVALID_TIME_FORMAT", "Time is empty")
    m = re.fullmatch(r"(\d{1,3}):(\d{1,2}):(\d{1,2})", s)
    if m:
        a, b, c = (int(x) for x in m.groups())
        if len(m.group(3)) == 1:
            c *= 10
        return _hms_to_seconds(a, b, c)
    m = re.fullmatch(r"(\d{1,3}):(\d{1,2}(?:\.\d+)?)", s)
    if m:
        secs = Decimal(m.group(2))
        if secs >= 60:
            raise AppError("INVALID_TIME_FORMAT", "Seconds must be below 60 in m:ss")
        return _check_decimals(Decimal(int(m.group(1))) * 60 + secs, "INVALID_TIME_FORMAT")
    if re.fullmatch(r"\d+(?:\.\d+)?|\.\d+", s):
        return _check_decimals(Decimal(s), "INVALID_TIME_FORMAT")
    raise AppError("INVALID_TIME_FORMAT", f"Cannot read '{s[:20]}' as a time (use 7.37, 0:07:37 or 1:02.5)")


def _parse_number(raw) -> Decimal:
    if isinstance(raw, bool):
        raise AppError("VALIDATION_FAILED", "Invalid number")
    if isinstance(raw, (int, float, Decimal)):
        d = Decimal(str(raw))
    else:
        s = _clean(raw).replace(",", ".")
        if not re.fullmatch(r"-?\d+(?:\.\d+)?|-?\.\d+", s):
            raise AppError("VALIDATION_FAILED", f"'{s[:20]}' is not a number")
        d = Decimal(s)
    if d < 0:
        raise AppError("VALUE_OUT_OF_RANGE", "Value cannot be negative")
    return _check_decimals(d)


def status_of(raw) -> str | None:
    if raw is None or isinstance(raw, (int, float, Decimal, time, timedelta, datetime)):
        return None
    s = _clean(raw).upper()
    return s if s in STATUSES else None


def parse_value(task_measure: str, unit: str, raw, grade_scale: set[str] | None = None) -> ParsedValue:
    """Parse one cell. Status words (OK/FOUL/DNS/DNF/DQ/CLEARED) are accepted for every measure."""
    if raw is None or (isinstance(raw, str) and not _clean(raw)):
        raise AppError("VALIDATION_FAILED", "Value is empty")
    st = status_of(raw)
    if st and st != "OK":
        return ParsedValue(None, None, st)
    if st == "OK":
        raise AppError("VALIDATION_FAILED", "OK needs a value")
    if task_measure == "TIME":
        if unit != "SECONDS":
            raise AppError("VALIDATION_FAILED", "Time tasks use SECONDS")
        return ParsedValue(parse_time(raw), None, "OK")
    if task_measure == "COUNT":
        d = _parse_number(raw)
        if d != d.to_integral_value():
            raise AppError("VALIDATION_FAILED", "Repetitions must be a whole number")
        if d > 999:
            raise AppError("VALUE_OUT_OF_RANGE", "Repetitions must be 0-999")
        return ParsedValue(d.quantize(Decimal(1)), None, "OK")
    if task_measure == "DISTANCE":
        d = _parse_number(raw)
        if d > Decimal("99.99"):
            raise AppError("VALUE_OUT_OF_RANGE", "Distance must be 0.00-99.99 metres")
        return ParsedValue(d, None, "OK")
    if task_measure == "GRADE":
        g = _clean(raw).upper()
        if grade_scale is not None and g not in {x.upper() for x in grade_scale}:
            raise AppError("VALIDATION_FAILED", f"Grade '{g[:8]}' is not in the grade scale")
        if not g or len(g) > 8:
            raise AppError("VALIDATION_FAILED", "Invalid grade")
        return ParsedValue(None, g, "OK")
    if task_measure == "POINTS":
        return ParsedValue(_parse_number(raw), None, "OK")
    raise AppError("VALIDATION_FAILED", f"Unknown measure {task_measure}")
