"""FileService: the only path to storage. Upload, duplicate policy, signed download, soft delete, purge,
usage, reconciliation and storage health (blueprint section 9).

Duplicate policy (decided): PAPER_SCAN -> reject (scan_dup_key unique), EXCEL/ATTACHMENT -> warning.
"""
from __future__ import annotations

import hashlib
import time
import uuid
from pathlib import PurePath

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.errors import AppError, not_found
from app.models import File, ImportBatch, Round, TestSession
from app.models.base import utcnow
from app.services.audit import audit, snapshot
from app.services.storage.base import StorageConflict, StorageNotFound
from app.services.storage.storage_factory import breaker, get_storage, storage_call
from app.validators.files import IMAGE_EXT, IMAGE_MIME, XLSX_MIME, validate_image, validate_xlsx

FOLDER = {"EXCEL": "excel", "PAPER_SCAN": "paper-scans", "ATTACHMENT": "attachments"}
WARN_LEVELS = (0.70, 0.85, 0.95)
_health_cache: dict = {"at": 0.0, "value": None}


def storage_key(edition_id: int, kind: str, ext: str, round_id: int | None, session_id: int | None) -> str:
    base = f"editions/{edition_id}"
    if round_id:
        base += f"/rounds/{round_id}"
        if session_id:
            base += f"/sessions/{session_id}"
    return f"{base}/{FOLDER[kind]}/{uuid.uuid4()}.{ext}"


def tracked_usage(db: Session) -> int:
    """Bytes still in the bucket per TiDB: includes soft-deleted rows, excludes purged ones."""
    return int(db.scalar(select(func.coalesce(func.sum(File.file_size), 0)).where(File.purged_at.is_(None))) or 0)


def usage_info(db: Session) -> dict:
    s = get_settings()
    used = tracked_usage(db)
    ratio = used / s.STORAGE_QUOTA_BYTES if s.STORAGE_QUOTA_BYTES else 0
    level = None
    for lv in WARN_LEVELS:
        if ratio >= lv:
            level = lv
    by_kind = db.execute(
        select(File.kind, func.count(), func.coalesce(func.sum(File.file_size), 0))
        .where(File.purged_at.is_(None)).group_by(File.kind)
    ).all()
    soft = db.scalar(select(func.coalesce(func.sum(File.file_size), 0)).where(
        File.deleted_at.is_not(None), File.purged_at.is_(None))) or 0
    return {"used_bytes": used, "quota_bytes": s.STORAGE_QUOTA_BYTES, "ratio": round(ratio, 4),
            "warning_level": level, "soft_deleted_bytes": int(soft),
            "by_kind": [{"kind": k, "count": c, "bytes": int(b)} for k, c, b in by_kind],
            "uploads_blocked": ratio >= 0.95}


def _validate(kind: str, data: bytes, original_name: str) -> tuple[str, str]:
    s = get_settings()
    ext = PurePath(original_name).suffix.lower()
    if kind == "EXCEL":
        if ext != ".xlsx":
            raise AppError("UNSUPPORTED_FILE_TYPE", "Only .xlsx Excel files are accepted")
        if len(data) > s.MAX_EXCEL_BYTES:
            raise AppError("FILE_TOO_LARGE", "Excel files are limited to 5 MB")
        validate_xlsx(data)
        return "xlsx", XLSX_MIME
    if ext in (".heic", ".heif"):
        raise AppError("UNSUPPORTED_FILE_TYPE", "HEIC/HEIF photos are not supported. Convert to JPG.")
    if ext not in IMAGE_EXT:
        raise AppError("UNSUPPORTED_FILE_TYPE", "Only JPG, PNG or WebP images are accepted")
    if len(data) > s.MAX_IMAGE_BYTES:
        raise AppError("FILE_TOO_LARGE", "Images are limited to 20 MB")
    sniffed = validate_image(data)
    return sniffed, IMAGE_MIME[sniffed]


def duplicate_files(db: Session, edition_id: int, kind: str, sha: str) -> list[File]:
    return list(db.scalars(select(File).where(File.edition_id == edition_id, File.kind == kind, File.sha256 == sha,
                                              File.deleted_at.is_(None))))


def store_upload(
    db: Session, p: Principal, *, data: bytes, original_name: str, kind: str, edition_id: int,
    round_id: int | None = None, session_id: int | None = None, commit: bool = True,
) -> tuple[File, list[dict]]:
    """Validate, apply the duplicate policy, upload to a NEW key, insert the files row.

    Storage failure -> 503 DOCUMENT_STORAGE_UNAVAILABLE and nothing is written. DB failure after upload ->
    compensating delete (ORPHAN_OBJECT audit row if that also fails).
    """
    if kind not in FOLDER:
        raise AppError("VALIDATION_FAILED", "Unknown file kind")
    if round_id:
        r = db.get(Round, round_id)
        if r is None or r.edition_id != edition_id:
            raise AppError("VALIDATION_FAILED", "Round does not belong to the edition")
    if session_id:
        ts = db.get(TestSession, session_id)
        if ts is None or (round_id and ts.round_id != round_id):
            raise AppError("VALIDATION_FAILED", "Session does not belong to the round")
    ext, mime = _validate(kind, data, original_name)
    sha = hashlib.sha256(data).hexdigest()
    usage = usage_info(db)
    if kind != "EXCEL" and usage["uploads_blocked"]:
        raise AppError("DOCUMENT_STORAGE_QUOTA_EXCEEDED", "Storage is 95% full; uploads of photos are paused")
    if usage["used_bytes"] + len(data) > usage["quota_bytes"]:
        raise AppError("DOCUMENT_STORAGE_QUOTA_EXCEEDED", "Storage quota would be exceeded")

    warnings: list[dict] = []
    dups = duplicate_files(db, edition_id, kind, sha)
    if dups and kind == "PAPER_SCAN":
        raise AppError("DUPLICATE_PAPER_SCAN", "This sheet photo was already uploaded",
                       {"existing_file_ids": [d.id for d in dups]})
    if dups:
        warnings.append({"code": "DUPLICATE_FILE_WARNING", "message": "An identical file was uploaded before",
                         "existing_file_ids": [d.id for d in dups]})

    key = storage_key(edition_id, kind, ext, round_id, session_id)
    backend = get_storage()
    storage_call("upload", key, data, mime)
    f = File(
        edition_id=edition_id, round_id=round_id, session_id=session_id, storage_provider=backend.provider,
        bucket_name=backend.bucket, storage_key=key, original_name=original_name[:255],
        stored_name=key.rsplit("/", 1)[-1], mime_type=mime, file_size=len(data), sha256=sha, kind=kind,
        uploaded_by=p.user_id, scan_dup_key=sha if kind == "PAPER_SCAN" else None,
    )
    try:
        db.add(f)
        db.flush()
        audit(db, p.user_id, "UPLOAD", "file", f.id, after=snapshot(f, ["kind", "original_name", "file_size", "sha256",
                                                                         "round_id", "session_id"]),
              edition_id=edition_id)
        if commit:
            db.commit()
    except IntegrityError:
        db.rollback()
        _compensate(db, p, key, edition_id)
        if kind == "PAPER_SCAN":
            raise AppError("DUPLICATE_PAPER_SCAN", "This sheet photo was already uploaded") from None
        raise
    except Exception:
        db.rollback()
        _compensate(db, p, key, edition_id)
        raise
    return f, warnings


def _compensate(db: Session, p: Principal, key: str, edition_id: int) -> None:
    try:
        storage_call("delete", key)
    except Exception:  # noqa: BLE001
        audit(db, p.user_id, "ORPHAN_OBJECT", "file", None, after={"storage_key": key}, edition_id=edition_id)
        db.commit()


def file_out(f: File) -> dict:
    return {
        "id": f.id, "edition_id": f.edition_id, "round_id": f.round_id, "session_id": f.session_id, "kind": f.kind,
        "original_name": f.original_name, "mime_type": f.mime_type, "file_size": f.file_size, "sha256": f.sha256,
        "uploaded_by": f.uploaded_by, "created_at": f.created_at, "deleted_at": f.deleted_at, "purged_at": f.purged_at,
    }


def get_file(db: Session, file_id: str) -> File:
    f = db.get(File, file_id)
    if f is None:
        raise not_found("File")
    return f


def signed_download(db: Session, p: Principal, f: File) -> dict:
    if f.deleted_at is not None or f.purged_at is not None:
        raise AppError("FILE_NOT_FOUND", "File was deleted")
    ttl = get_settings().SIGNED_URL_TTL_SECONDS
    try:
        url = storage_call("signed_url", f.storage_key, ttl, f.original_name)
    except StorageNotFound:
        raise AppError("FILE_NOT_FOUND", "File is missing from storage; run reconciliation") from None
    if f.kind == "PAPER_SCAN":
        audit(db, p.user_id, "DOWNLOAD", "file", f.id, edition_id=f.edition_id)
        db.commit()
    return {"url": url, "expires_in": ttl}  # never stored


def soft_delete(db: Session, p: Principal, f: File, reason: str | None) -> None:
    if f.deleted_at is not None:
        return
    f.deleted_at, f.deleted_by = utcnow(), p.user_id
    f.scan_dup_key = None  # a deleted scan may be uploaded again
    audit(db, p.user_id, "SOFT_DELETE", "file", f.id, reason=reason, edition_id=f.edition_id)
    db.commit()


def purge(db: Session, p: Principal, f: File, reason: str) -> None:
    if not reason or len(reason.strip()) < 3:
        raise AppError("VALIDATION_FAILED", "A reason is required to purge a file")
    if f.purged_at is not None:
        return
    in_use = db.scalar(select(func.count()).select_from(ImportBatch).where(
        ImportBatch.file_id == f.id, ImportBatch.status.in_(("VALIDATED", "COMMITTED", "PARTIAL"))))
    if in_use:
        raise AppError("IN_USE", "File is the source of an import batch and cannot be purged")
    try:
        storage_call("delete", f.storage_key)
    except StorageNotFound:
        pass
    now = utcnow()
    if f.deleted_at is None:
        f.deleted_at, f.deleted_by = now, p.user_id
    f.purged_at, f.purged_by, f.scan_dup_key = now, p.user_id, None
    audit(db, p.user_id, "PURGE", "file", f.id, reason=reason.strip(), edition_id=f.edition_id)
    db.commit()


def reconcile(db: Session, p: Principal) -> dict:
    backend = get_storage()
    objects = storage_call("list_all", "editions")
    in_bucket = {o.key: o.size for o in objects}
    rows = db.execute(select(File.id, File.storage_key, File.file_size).where(
        File.purged_at.is_(None), File.bucket_name == backend.bucket)).all()
    known = {r.storage_key: r for r in rows}
    orphans = sorted(set(in_bucket) - set(known))
    missing = [{"file_id": known[k].id, "storage_key": k} for k in sorted(set(known) - set(in_bucket))]
    physical = sum(v or 0 for v in in_bucket.values())
    result = {"objects": len(in_bucket), "physical_bytes": physical, "tracked_bytes": tracked_usage(db),
              "orphans": orphans[:500], "orphan_count": len(orphans), "missing": missing[:500],
              "missing_count": len(missing), "checked_at": utcnow().isoformat()}
    audit(db, p.user_id, "RECONCILE", "storage", backend.bucket, after={k: v for k, v in result.items()
                                                                         if k not in ("orphans", "missing")})
    db.commit()
    return result


def storage_health(force: bool = False) -> dict:
    now = time.monotonic()
    if not force and _health_cache["value"] and now - _health_cache["at"] < 60:
        return _health_cache["value"]
    try:
        storage_call("ping")
        value = {"status": "ok", "breaker": breaker.state}
    except AppError:
        value = {"status": "unavailable", "breaker": breaker.state}
    except (StorageConflict, StorageNotFound):
        value = {"status": "ok", "breaker": breaker.state}
    _health_cache.update(at=now, value=value)
    return value
