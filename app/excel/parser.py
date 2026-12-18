"""Workbook reading helpers (openpyxl read-only, from memory) and value parsing for imports."""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

from app.core.errors import AppError
from app.excel.mapping import PARTICIPANT_INDEX, RESULT_INDEX, header_key, match_task

MAX_ROWS = 20000
STATUS_WORDS = {"FOUL": "FOUL", "DNS": "DNS", "DNF": "DNF", "DQ": "DQ"}


def cell_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, time):
        return f"{v.hour}:{v.minute:02d}:{v.second:02d}"
    if isinstance(v, timedelta):
        s = int(v.total_seconds())
        return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"
    if isinstance(v, datetime):
        if v.year < 1901:  # Excel time-of-day stored on the 1899/1900 epoch
            return f"{v.hour}:{v.minute:02d}:{v.second:02d}"
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return re.sub(r"\s+", " ", str(v).replace("\xa0", " ").replace("​", "")).strip()


@dataclass
class Sheet:
    title: str
    rows: list[tuple]  # all rows, values only (1-based excel row = index + 1)
    meta: dict[str, str]
    meta_tasks: dict[str, int]  # header text -> task id (our template)


def open_workbook(data: bytes) -> Sheet:
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001
        raise AppError("FILE_CONTENT_INVALID", "The Excel file could not be read") from None
    try:
        meta: dict[str, str] = {}
        meta_tasks: dict[str, int] = {}
        if "_meta" in wb.sheetnames:
            for row in wb["_meta"].iter_rows(values_only=True):
                if not row or row[0] is None:
                    continue
                k = cell_str(row[0])
                if k == "task_column" and len(row) >= 3 and row[1] is not None and row[2] is not None:
                    try:
                        meta_tasks[cell_str(row[1])] = int(float(row[2]))
                    except (TypeError, ValueError):
                        pass
                elif len(row) >= 2:
                    meta[k] = cell_str(row[1])
        ws = None
        for name in wb.sheetnames:
            if name != "_meta":
                ws = wb[name]
                break
        if ws is None:
            raise AppError("FILE_CONTENT_INVALID", "Workbook has no data sheet")
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_ROWS:
                raise AppError("FILE_CONTENT_INVALID", f"Too many rows (max {MAX_ROWS})")
            rows.append(tuple(row))
        return Sheet(ws.title, rows, meta, meta_tasks)
    finally:
        wb.close()


def find_header_row(rows: list[tuple], index: dict[str, str], refs=None, max_scan: int = 15) -> int | None:
    """0-based index of the best header row in the first rows (needs a name/reg/id column)."""
    best, best_score = None, 0
    for i, row in enumerate(rows[:max_scan]):
        keys = [header_key(c) for c in row if c is not None and cell_str(c)]
        targets = {index[k] for k in keys if k in index}
        score = len(targets)
        if refs:
            score += sum(1 for k in keys if k not in index and match_task(k, refs)[0])
        if not ({"name", "reg_no", "enrollment_id"} & targets):
            continue
        if score > best_score:
            best, best_score = i, score
    return best if best_score >= 2 else None


def find_participant_header(rows):
    return find_header_row(rows, PARTICIPANT_INDEX)


def find_result_header(rows, refs):
    return find_header_row(rows, RESULT_INDEX, refs)


# ------------------------------------------------------------------------------------------- values
@dataclass
class Parsed:
    value_num: Decimal | None
    value_grade: str | None
    status: str


def _dec(text: str) -> Decimal:
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise AppError("VALUE_OUT_OF_RANGE", f"'{text}' is not a number") from None
    if not d.is_finite():
        raise AppError("VALUE_OUT_OF_RANGE", f"'{text}' is not a number")
    return d


def local_parse_time(raw: str) -> Decimal:
    """Accepts 7.37 | 0:07:37 (sheet convention: seconds:hundredths) | 0:07.37 | 1:02.5 (m:ss.f)."""
    t = raw.strip()
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return _dec(t)
    m = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})", t)
    if m:
        h, a, b = (int(x) for x in m.groups())
        if h == 0:
            return _dec(f"{a}.{b:02d}")
        return Decimal(h * 3600 + a * 60 + b)
    m = re.fullmatch(r"(\d+):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        mins, secs = int(m.group(1)), _dec(m.group(2))
        return Decimal(mins * 60) + secs
    raise AppError("INVALID_TIME_FORMAT", f"'{raw}' is not a valid time (use 7.37 or 0:07:37)")


def parse_cell(measure: str, unit: str, raw: str, grades: list[str]) -> Parsed:
    """Prefers fork B3's engine parser (single source of truth); falls back to an equivalent local parser."""
    try:
        from app.engine.parse import parse_value  # type: ignore
    except ImportError:
        parse_value = None
    if parse_value is not None:
        try:
            pv = parse_value(measure, unit, raw, grades)
        except AppError:
            raise
        except TypeError:
            pv = None
        if pv is not None:
            return Parsed(getattr(pv, "value_num", None), getattr(pv, "value_grade", None),
                          getattr(pv, "status", "OK"))
    word = raw.strip().upper()
    if word in STATUS_WORDS and not (measure == "GRADE" and word in [g.upper() for g in grades]):
        return Parsed(None, None, STATUS_WORDS[word])
    if measure == "GRADE":
        g = word
        if g not in [x.upper() for x in grades]:
            raise AppError("VALUE_OUT_OF_RANGE", f"'{raw}' is not a valid grade ({', '.join(grades)})")
        return Parsed(None, g, "OK")
    if measure == "TIME":
        v = local_parse_time(raw)
    else:
        v = _dec(raw.replace(",", ""))
        if measure == "COUNT" and v != v.to_integral_value():
            raise AppError("VALUE_OUT_OF_RANGE", f"'{raw}' must be a whole number")
    if v < 0:
        raise AppError("VALUE_OUT_OF_RANGE", "Value cannot be negative")
    if v.as_tuple().exponent < -3:
        v = v.quantize(Decimal("0.001"))
    return Parsed(v, None, "OK")


def parse_date(raw: str) -> date | None:
    t = raw.strip()
    if not t:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


DATE_IN_TEXT = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\b")


def dates_in(text: str) -> list[date]:
    out = []
    for d, m, y in DATE_IN_TEXT.findall(text):
        yy = int(y) + (2000 if len(y) == 2 else 0)
        try:
            out.append(date(yy, int(m), int(d)))
        except ValueError:
            pass
    return out
