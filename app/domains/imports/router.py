"""/api/imports and /api/sessions/{id}/imports (F4 participant import, F9 result import, W3)."""
from __future__ import annotations

import io

from fastapi import APIRouter, Depends, File as FileParam, Form, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.deps import require_any
from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.files.router import FILE_OPS, acquire_file_slot, read_upload
from app.domains.imports import service as svc
from app.models import ImportBatch, ImportMappingProfile, ImportRow
from app.services.common import paginate

router = APIRouter(tags=["imports"])
ANY_IMPORT = require_any("participants.manage", "results.import")


class CommitIn(TrimmedModel):
    confirm_duplicate: bool = False
    skip_rows: list[int] = []
    confirm_rows: list[int] = []  # participant rows flagged DUPLICATE_PARTICIPANT confirmed as different people
    reason: str | None = Field(default=None, max_length=500)


class MappingIn(TrimmedModel):
    mapping: dict[str, int | str]
    save_as: str | None = Field(default=None, max_length=120)


class RevertIn(TrimmedModel):
    reason: str = Field(min_length=3, max_length=500)
    confirm_cells: list[int] = []


def _upload(file: UploadFile) -> tuple[bytes, str]:
    acquire_file_slot()
    try:
        data = read_upload(file, get_settings().MAX_EXCEL_BYTES)
    finally:
        FILE_OPS.release()
    return data, file.filename or "upload.xlsx"


@router.post("/imports/participants", status_code=201)
def import_participants(edition_id: int = Form(...), file: UploadFile = FileParam(...),
                        p: Principal = Depends(require_any("participants.manage")), db: Session = Depends(get_db)):
    data, name = _upload(file)
    b = svc.upload_participants(db, p, edition_id, data, name)
    return svc.batch_out(db, b)


@router.post("/sessions/{session_id}/imports", status_code=201)
def import_results(session_id: int, file: UploadFile = FileParam(...), mapping_profile_id: int | None = Form(None),
                   p: Principal = Depends(require_any("results.import")), db: Session = Depends(get_db)):
    data, name = _upload(file)
    b = svc.upload_results(db, p, session_id, data, name, mapping_profile_id)
    return svc.batch_out(db, b)


@router.get("/imports")
def list_imports(edition_id: int, kind: str | None = None, status: str | None = None, session_id: int | None = None,
                 round_id: int | None = None, page: int = 1, page_size: int = Query(50, le=500),
                 p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    stmt = select(ImportBatch).where(ImportBatch.edition_id == edition_id).order_by(ImportBatch.created_at.desc(),
                                                                                    ImportBatch.id.desc())
    conds = []
    if p.allowed("participants.manage", edition_id=edition_id):
        conds.append(ImportBatch.kind.in_(("PARTICIPANTS", "COLLEGES")))
    g = p.grant("results.import", edition_id)
    if g == "full":
        conds.append(ImportBatch.kind == "RESULTS")
    elif g == "scoped":
        for s in p.scoped_rows("results.import", edition_id) or []:
            c = ImportBatch.kind == "RESULTS"
            if s.round_id:
                c = c & (ImportBatch.round_id == s.round_id)
            if s.session_id:
                c = c & (ImportBatch.session_id == s.session_id)
            conds.append(c)
    if not conds:
        raise AppError("OUT_OF_SCOPE", "No import access in this edition")
    stmt = stmt.where(or_(*conds))
    for col, val in ((ImportBatch.kind, kind), (ImportBatch.status, status), (ImportBatch.session_id, session_id),
                     (ImportBatch.round_id, round_id)):
        if val:
            stmt = stmt.where(col == val)
    res = paginate(db, stmt, page, page_size)
    res["items"] = [svc.batch_out(db, b) for b in res["items"]]
    return res


@router.get("/imports/mapping-profiles")
def list_mapping_profiles(edition_id: int, p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    rows = db.scalars(select(ImportMappingProfile).where(ImportMappingProfile.edition_id == edition_id)
                      .order_by(ImportMappingProfile.name))
    return [{"id": m.id, "name": m.name, "kind": m.kind, "mapping": m.mapping, "created_at": m.created_at} for m in rows]


@router.get("/imports/{batch_id}")
def get_import(batch_id: int, p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    b = svc.get_batch(db, batch_id)
    svc.check_batch_access(p, b)
    return svc.batch_out(db, b)


@router.get("/imports/{batch_id}/rows")
def get_import_rows(batch_id: int, status: str | None = None, page: int = 1, page_size: int = Query(100, le=500),
                    p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    b = svc.get_batch(db, batch_id)
    svc.check_batch_access(p, b)
    stmt = select(ImportRow).where(ImportRow.batch_id == b.id).order_by(ImportRow.row_no)
    if status:
        stmt = stmt.where(ImportRow.status.in_(status.split(",")))
    res = paginate(db, stmt, page, page_size)
    res["items"] = [svc.row_out(r) for r in res["items"]]
    return res


@router.post("/imports/{batch_id}/mapping")
def set_mapping(batch_id: int, body: MappingIn, p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    b = svc.get_batch(db, batch_id)
    svc.check_batch_access(p, b)
    return svc.batch_out(db, svc.apply_mapping(db, p, b, body.mapping, body.save_as))


@router.post("/imports/{batch_id}/commit")
def commit_import(batch_id: int, body: CommitIn, p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    b = svc.get_batch(db, batch_id)
    b = svc.commit_batch(db, p, b, confirm_duplicate=body.confirm_duplicate, skip_rows=body.skip_rows,
                         confirm_rows=body.confirm_rows, reason=body.reason)
    return svc.batch_out(db, b)


@router.post("/imports/{batch_id}/revert")
def revert_import(batch_id: int, body: RevertIn, p: Principal = Depends(require_any("rounds.manage")),
                  db: Session = Depends(get_db)):
    b = svc.get_batch(db, batch_id)
    res = svc.revert_batch(db, p, b, reason=body.reason, confirm_cells=body.confirm_cells)
    return {**svc.batch_out(db, b), "result": res}


@router.get("/imports/{batch_id}/errors.xlsx")
def import_errors(batch_id: int, p: Principal = Depends(ANY_IMPORT), db: Session = Depends(get_db)):
    from app.excel.writer import import_errors_workbook

    b = svc.get_batch(db, batch_id)
    svc.check_batch_access(p, b)
    data = import_errors_workbook(db, b)
    return StreamingResponse(io.BytesIO(data), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="import-{b.id}-errors.xlsx"'})
