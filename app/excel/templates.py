"""Session score-sheet template (.xlsx): paper-like header block, hidden id column, tasks with units, _meta sheet.

Layout matches the paper sheets the parser already understands: header lines 1-5, column header on row 6, a
units/instructions row 7, data from row 8.
"""
from __future__ import annotations

import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

TEMPLATE_VERSION = "laksh-sheet-v1"
UNIT_LABEL = {"SECONDS": "s", "REPS": "reps", "METRES": "m", "GRADE": "grade", "POINTS": "pts"}
HEADER_ROW = 6
DATA_ROW = 8


def task_header(t) -> str:
    return f"{t.name} ({UNIT_LABEL.get(t.unit, t.unit.lower())})"


def session_sheet_xlsx(*, edition, round_, session, venue, tasks, grades: dict[int, list[str]],
                       entries: list[dict]) -> bytes:
    """entries: [{enrollment_id, sr_no, reg_no, name, college, category}] in SR order."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet"
    bold = Font(bold=True)
    ws["B1"] = edition.name.upper()
    ws["B1"].font = Font(bold=True, size=14)
    ws["B2"] = f"{round_.name} ({round_.code})"
    ws["B2"].font = bold
    ws["B3"] = f"Venue: {venue.name}    Date: {session.session_date.strftime('%d-%m-%Y')}    Slot: {session.slot_label}"
    ws["B4"] = (f"Session #{session.id}. Times: 7.37 or 0:07:37 (seconds). Status words allowed: FOUL, DNS, DNF, DQ. "
                "Write penalties in Remarks.")
    ws["B5"] = "Do not change the hidden first column or the _meta sheet."
    headers = ["ENROLLMENT_ID", "SR NO", "REG NO", "NAME", "COLLEGE", "CATEGORY"] + [task_header(t) for t in tasks] + ["REMARKS"]
    fill = PatternFill("solid", fgColor="DDE4EE")
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=HEADER_ROW, column=i, value=h)
        c.font, c.fill = bold, fill
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for j, t in enumerate(tasks):
        hint = "/".join(grades.get(t.id, [])) if t.measure == "GRADE" else (
            "seconds" if t.unit == "SECONDS" else UNIT_LABEL.get(t.unit, ""))
        ws.cell(row=7, column=7 + j, value=f"({hint})").font = Font(italic=True, size=8)
    for k, e in enumerate(entries):
        r = DATA_ROW + k
        ws.cell(row=r, column=1, value=e["enrollment_id"])
        ws.cell(row=r, column=2, value=e["sr_no"])
        ws.cell(row=r, column=3, value=e["reg_no"])
        ws.cell(row=r, column=4, value=e["name"])
        ws.cell(row=r, column=5, value=e["college"])
        ws.cell(row=r, column=6, value=e["category"])
        for j in range(len(tasks)):
            ws.cell(row=r, column=7 + j).number_format = "@"  # keep 0:07:37 as typed text
    last = DATA_ROW + max(len(entries), 1) - 1
    for j, t in enumerate(tasks):
        if t.measure == "GRADE" and grades.get(t.id):
            dv = DataValidation(type="list", formula1='"' + ",".join(grades[t.id] + ["FOUL", "DNS", "DNF", "DQ"]) + '"',
                                allow_blank=True)
            col = get_column_letter(7 + j)
            dv.add(f"{col}{DATA_ROW}:{col}{last}")
            ws.add_data_validation(dv)
    ws.column_dimensions["A"].hidden = True
    for col, w in (("B", 7), ("C", 11), ("D", 26), ("E", 26), ("F", 16)):
        ws.column_dimensions[col].width = w
    for j in range(len(tasks)):
        ws.column_dimensions[get_column_letter(7 + j)].width = 13
    ws.column_dimensions[get_column_letter(7 + len(tasks))].width = 32
    ws.freeze_panes = f"E{DATA_ROW}"

    meta = wb.create_sheet("_meta")
    for k, v in (("template_version", TEMPLATE_VERSION), ("edition_id", edition.id), ("round_id", round_.id),
                 ("session_id", session.id), ("header_row", HEADER_ROW), ("data_row", DATA_ROW)):
        meta.append([k, v])
    for t in tasks:
        meta.append(["task_column", task_header(t), t.id])
    meta.sheet_state = "hidden"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
