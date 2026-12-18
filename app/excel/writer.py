"""Excel writers: generic report sections (write-only, streamed), import error report, full edition export."""
from __future__ import annotations

import io
import json
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ImportBatch, ImportRow

BOLD = Font(bold=True)
TITLE = Font(bold=True, size=14)
HEAD_FILL = PatternFill("solid", fgColor="DDE4EE")


@dataclass
class Section:
    title: str
    columns: list[str]
    rows: list[list[Any]] = field(default_factory=list)
    widths: list[float] | None = None


@dataclass
class Report:
    title: str
    subtitle_lines: list[str]
    sections: list[Section]
    filename: str
    landscape: bool = True


def xl_value(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, default=str, ensure_ascii=False)[:32000]
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, str):
        if v[:1] in ("=", "+", "-", "@") and not _numeric(v):  # formula injection guard
            return "'" + v
        return v[:32000]
    return v


def _numeric(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _cell(ws, value, font=None, fill=None, wrap=False):
    c = WriteOnlyCell(ws, value=xl_value(value))
    if font:
        c.font = font
    if fill:
        c.fill = fill
    if wrap:
        c.alignment = Alignment(wrap_text=True, vertical="top")
    return c


def report_xlsx(rep: Report) -> bytes:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet((rep.title or "Report")[:31].replace("/", "-"))
    ncols = max((len(s.columns) for s in rep.sections), default=1)
    widths = [14.0] * ncols
    for s in rep.sections:
        for i, w in enumerate(s.widths or []):
            if i < ncols:
                widths[i] = max(widths[i], w)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.append([_cell(ws, rep.title, TITLE)])
    for line in rep.subtitle_lines:
        ws.append([line])
    ws.append([])
    for s in rep.sections:
        if s.title:
            ws.append([_cell(ws, s.title, BOLD)])
        ws.append([_cell(ws, h, BOLD, HEAD_FILL) for h in s.columns])
        for r in s.rows:
            ws.append([xl_value(v) for v in r])
        if not s.rows:
            ws.append(["(no rows)"])
        ws.append([])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def import_errors_workbook(db: Session, b: ImportBatch) -> bytes:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Import report")
    for i, w in enumerate((8, 10, 28, 16, 70), 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.append([_cell(ws, f"Import #{b.id} ({b.kind}) - status {b.status}", TITLE)])
    counts = b.counts or {}
    ws.append([f"Rows: {counts.get('total', 0)}  OK: {counts.get('ok', 0)}  Warnings: {counts.get('warning', 0)}  "
               f"Errors: {counts.get('error', 0)}"])
    for w in counts.get("warnings", []):
        ws.append([f"File warning: {w.get('message')}"])
    if counts.get("unmapped_columns"):
        ws.append(["Unmapped columns: " + ", ".join(counts["unmapped_columns"])])
    ws.append([])
    ws.append([_cell(ws, h, BOLD, HEAD_FILL) for h in ("Row", "Status", "Name", "Reg No", "Messages")])
    stmt = (select(ImportRow).where(ImportRow.batch_id == b.id, ImportRow.status.in_(("ERROR", "WARNING", "SKIPPED")))
            .order_by(ImportRow.row_no))
    for r in db.scalars(stmt):
        pl = r.payload or {}
        name = pl.get("full_name") or pl.get("name") or (pl.get("identity") or {}).get("name")
        reg = pl.get("reg_no") or (pl.get("identity") or {}).get("reg_no")
        text = "\n".join(f"[{m.get('level')}] {m.get('message')}" for m in (r.messages or []))
        ws.append([r.row_no, r.status, xl_value(name), xl_value(reg), _cell(ws, text, wrap=True)])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _export_value(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (dict, list)):
        return json.dumps(v, default=str, ensure_ascii=False)[:32000]
    if isinstance(v, bool):
        return int(v)
    return xl_value(v)


def export_tables(db: Session, tables: list[tuple[str, Any, Any, set[str]]]) -> str:
    """tables: (sheet_name, model, where-clause or None, excluded columns). Returns a temp file path."""
    wb = Workbook(write_only=True)
    for sheet_name, model, where, exclude in tables:
        ws = wb.create_sheet(sheet_name[:31])
        cols = [c.key for c in sa_inspect(model).mapper.column_attrs if c.key not in exclude]
        ws.append([_cell(ws, c, BOLD) for c in cols])
        stmt = select(model)
        if where is not None:
            stmt = stmt.where(where)
        pk = sa_inspect(model).mapper.primary_key[0]
        stmt = stmt.order_by(pk)
        for obj in db.execute(stmt.execution_options(yield_per=1000)).scalars():
            ws.append([_export_value(getattr(obj, c)) for c in cols])
    tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    tmp.close()
    wb.save(tmp.name)
    return tmp.name
