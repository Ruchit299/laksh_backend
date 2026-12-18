"""Shared domain helpers: normalisation, pagination, round locking and generation bumps."""
from __future__ import annotations

import re
from typing import Any, TypeVar

from pydantic import BaseModel
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError, not_found
from app.models import Edition, Round, RoundApproval
from app.models.base import utcnow

T = TypeVar("T")
MAX_PAGE_SIZE = 500


def norm(text: str | None) -> str:
    """Upper-case, trim, collapse whitespace, drop non-breaking spaces (sample sheets contain \\xa0)."""
    if text is None:
        return ""
    t = str(text).replace("\xa0", " ").replace("​", "")
    return re.sub(r"\s+", " ", t).strip().upper()


def clean_name(text: str | None) -> str:
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text).replace("\xa0", " ")).strip()


def dec_out(d) -> str | None:
    """Decimal -> exact plain string ('7.37', '34.29', '12'); never float. Use for every measured value in JSON."""
    if d is None:
        return None
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


class Page(BaseModel):
    items: list[Any]
    total: int
    page: int
    page_size: int


def paginate(db: Session, stmt: Select, page: int = 1, page_size: int = 50, mapper=None) -> dict:
    page = max(page, 1)
    page_size = min(max(page_size, 1), MAX_PAGE_SIZE)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    rows = db.execute(stmt.limit(page_size).offset((page - 1) * page_size)).all()
    items = [mapper(r) if mapper else r[0] for r in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def get_or_404(db: Session, model: type[T], ident: Any, what: str | None = None) -> T:
    obj = db.get(model, ident)
    if obj is None or getattr(obj, "deleted_at", None) is not None:
        raise not_found(what or model.__name__)
    return obj


def check_row_version(obj: Any, expected: int | None) -> None:
    if expected is not None and getattr(obj, "row_version", None) != expected:
        raise AppError("VERSION_CONFLICT", "This record was changed by someone else; reload and retry",
                       {"current_row_version": obj.row_version})


def touch(obj: Any, actor_id: int | None) -> None:
    if hasattr(obj, "row_version"):
        obj.row_version = (obj.row_version or 0) + 1
    if hasattr(obj, "updated_by"):
        obj.updated_by = actor_id
        obj.updated_at = utcnow()


def lock_round(db: Session, round_id: int) -> Round:
    """Row lock on the round (pessimistic TiDB txn). Always taken first, before any cell lock."""
    r = db.scalar(select(Round).where(Round.id == round_id).with_for_update())
    if r is None:
        raise not_found("Round")
    return r


def edition_writable(db: Session, edition_id: int) -> Edition:
    ed = db.get(Edition, edition_id)
    if ed is None:
        raise not_found("Edition")
    if ed.status == "ARCHIVED":
        raise AppError("INVALID_STATE", "Edition is archived and read-only")
    return ed


def invalidate_approvals(db: Session, r: Round, actor_id: int | None, reason: str) -> None:
    """Any data/config change after approval: INVALIDATED row + back to UNDER_REVIEW."""
    if r.status == "APPROVED":
        r.status = "UNDER_REVIEW"
    has_approval = db.scalar(
        select(func.count()).select_from(RoundApproval).where(
            RoundApproval.round_id == r.id, RoundApproval.action == "APPROVED"
        )
    )
    if has_approval:
        db.add(RoundApproval(round_id=r.id, category_id=None, action="INVALIDATED", actor_id=actor_id,
                             reason=reason[:500], rule_version=r.rule_version, calc_generation=r.data_generation,
                             snapshot=None))


def bump_data(db: Session, r: Round, actor_id: int | None, reason: str = "data changed") -> None:
    r.data_generation = (r.data_generation or 0) + 1
    if r.status in ("APPROVED", "UNDER_REVIEW"):
        invalidate_approvals(db, r, actor_id, reason)


def bump_rules(db: Session, r: Round, actor_id: int | None, reason: str = "configuration changed") -> None:
    r.rule_version = (r.rule_version or 0) + 1
    bump_data(db, r, actor_id, reason)


def require_round_status(r: Round, *allowed: str) -> None:
    if r.status == "LOCKED" and "LOCKED" not in allowed:
        raise AppError("ROUND_LOCKED", "Round is locked")
    if r.status not in allowed:
        raise AppError("INVALID_STATE", f"Round is {r.status}; allowed: {', '.join(allowed)}")
