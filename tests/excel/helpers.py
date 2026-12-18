"""Workbook builders mimicking the 2023 paper/Excel sheets (header lines 1-5, header row 6, data from row 8)."""
from __future__ import annotations

import io
import zipfile

from openpyxl import Workbook, load_workbook

from app.models import Participant, PenaltyAlias, PenaltyType
from app.services.common import norm


def to_bytes(wb: Workbook) -> bytes:
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def names(db, world) -> list[str]:
    return [db.get(Participant, e.participant_id).full_name for e in world.enrollments]


def result_sheet(rows: list[list], extra_headers: list[str] | None = None, venue_line: str | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "KSV MEN"
    ws["A1"] = "KADI SARVA VISHWAVIDYALAYA"
    ws["A2"] = "LAKSH SEASON-6"
    ws["A3"] = "BATTERY TEST - KSV MEN"
    ws["A4"] = venue_line or "VENUE: GANDHINAGAR   DATE: 01-12-2026   SLOT 1"
    headers = ["SR No.", "Name", "College", "60 Mt", "Shuttle Run 6x10", "V Drill", "Total", "Situp", "Pushup", "SBJ",
               "Coordination", "Remarks"] + (extra_headers or [])
    for i, h in enumerate(headers, 1):
        ws.cell(row=6, column=i, value=h)
    ws.cell(row=7, column=4, value="(sec)")
    for k, r in enumerate(rows):
        for i, v in enumerate(r, 1):
            ws.cell(row=8 + k, column=i, value=v)
    return to_bytes(wb)


def participant_sheet(rows: list[list], title_rows: int = 2) -> bytes:
    wb = Workbook()
    ws = wb.active
    for i in range(title_rows):
        ws.cell(row=i + 1, column=1, value=f"LAKSH SEASON-6 REGISTRATION {i}")
    hdr = title_rows + 1
    for i, h in enumerate(["Sr No", "Name of Player", "Gender", "College Name", "Mobile No", "Email ID"], 1):
        ws.cell(row=hdr, column=i, value=h)
    for k, r in enumerate(rows):
        for i, v in enumerate(r, 1):
            ws.cell(row=hdr + 1 + k, column=i, value=v)
    return to_bytes(wb)


def macro_xlsx() -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/vbaProject.bin", b"\x00" * 10)
    return b.getvalue()


def add_penalty_alias(db, world, code="MISS_TOUCH", label="Miss touch", alias="MISS TOUCH", effect="ADD_TIME",
                      unit="SECONDS") -> PenaltyType:
    pt = PenaltyType(edition_id=world.edition.id, code=code, label=label, effect=effect, value_unit=unit)
    db.add(pt)
    db.flush()
    db.add(PenaltyAlias(edition_id=world.edition.id, penalty_type_id=pt.id, alias=alias, alias_norm=norm(alias)))
    db.commit()
    return pt


def fill_template(data: bytes, values: dict[int, list]) -> bytes:
    """values: enrollment_id -> list of task cell values in template order."""
    wb = load_workbook(io.BytesIO(data))
    ws = wb["Sheet"]
    for row in ws.iter_rows(min_row=8):
        eid = row[0].value
        if eid in values:
            for j, v in enumerate(values[eid]):
                row[6 + j].value = v
    return to_bytes(wb)
