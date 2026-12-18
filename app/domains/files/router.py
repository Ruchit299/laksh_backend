"""/api/files and /api/admin/files/{id}/purge."""
from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, File as FileParam, Form, Query, UploadFile
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import get_principal, require
from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.core.ratelimit import hit
from app.domains.files import service as fs
from app.models import File
from app.services.common import paginate

router = APIRouter(tags=["files"])
FILE_OPS = threading.BoundedSemaphore(2)  # at most 2 concurrent file operations (memory budget)


class ReasonIn(TrimmedModel):
    reason: str | None = Field(default=None, max_length=500)


class PurgeIn(TrimmedModel):
    reason: str = Field(min_length=3, max_length=500)


def read_upload(upload: UploadFile, limit: int) -> bytes:
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise AppError("FILE_TOO_LARGE", "File is larger than allowed")
    return data


def acquire_file_slot():
    if not FILE_OPS.acquire(timeout=30):
        raise AppError("RATE_LIMITED", "Server busy with other uploads, retry shortly")


@router.post("/files", status_code=201)
def upload_file(
    kind: str = Form(..., pattern="^(PAPER_SCAN|ATTACHMENT)$"),
    edition_id: int = Form(...),
    round_id: int | None = Form(None),
    session_id: int | None = Form(None),
    file: UploadFile = FileParam(...),
    p: Principal = Depends(require("files.upload")),
    db: Session = Depends(get_db),
):
    p.check("files.upload", edition_id=edition_id, round_id=round_id, session_id=session_id)
    hit("upload", str(p.user_id), get_settings().UPLOAD_RATE)
    acquire_file_slot()
    try:
        data = read_upload(file, get_settings().MAX_IMAGE_BYTES)
        f, warnings = fs.store_upload(db, p, data=data, original_name=file.filename or "upload", kind=kind,
                                      edition_id=edition_id, round_id=round_id, session_id=session_id)
    finally:
        FILE_OPS.release()
    return {**fs.file_out(f), "warnings": warnings}


@router.get("/files")
def list_files(
    edition_id: int, round_id: int | None = None, session_id: int | None = None, kind: str | None = None,
    include_deleted: bool = False, page: int = 1, page_size: int = Query(50, le=500),
    p: Principal = Depends(require("files.read")), db: Session = Depends(get_db),
):
    scopes = p.scoped_rows("files.read", edition_id)
    stmt = select(File).where(File.edition_id == edition_id, File.purged_at.is_(None)).order_by(File.created_at.desc())
    if scopes is not None:
        if not scopes:
            raise AppError("OUT_OF_SCOPE", "No file scope in this edition")
        rounds = {s.round_id for s in scopes}
        sessions = {s.session_id for s in scopes}
        if None not in rounds:
            stmt = stmt.where(File.round_id.in_(rounds))
        if None not in sessions:
            stmt = stmt.where(File.session_id.in_(sessions))
    if round_id:
        stmt = stmt.where(File.round_id == round_id)
    if session_id:
        stmt = stmt.where(File.session_id == session_id)
    if kind:
        stmt = stmt.where(File.kind == kind)
    if not include_deleted:
        stmt = stmt.where(File.deleted_at.is_(None))
    res = paginate(db, stmt, page, page_size)
    res["items"] = [fs.file_out(f) for f in res["items"]]
    return res


def _readable(db: Session, p: Principal, file_id: str) -> File:
    f = fs.get_file(db, file_id)
    p.check("files.read", edition_id=f.edition_id, round_id=f.round_id, session_id=f.session_id)
    return f


@router.get("/files/{file_id}")
def get_file(file_id: str, p: Principal = Depends(require("files.read")), db: Session = Depends(get_db)):
    return fs.file_out(_readable(db, p, file_id))


@router.get("/files/{file_id}/download")
def download(file_id: str, p: Principal = Depends(require("files.read")), db: Session = Depends(get_db)):
    return fs.signed_download(db, p, _readable(db, p, file_id))


@router.delete("/files/{file_id}")
def delete_file(file_id: str, body: ReasonIn | None = None, p: Principal = Depends(require("files.delete")),
                db: Session = Depends(get_db)):
    f = fs.get_file(db, file_id)
    p.check("files.delete", edition_id=f.edition_id)
    fs.soft_delete(db, p, f, body.reason if body else None)
    return fs.file_out(f)


@router.post("/admin/files/{file_id}/purge")
def purge_file(file_id: str, body: PurgeIn, p: Principal = Depends(require("files.purge")),
               db: Session = Depends(get_db)):
    f = fs.get_file(db, file_id)
    fs.purge(db, p, f, body.reason)
    return fs.file_out(f)


__all__ = ["router", "read_upload", "acquire_file_slot", "FILE_OPS", "get_principal"]
