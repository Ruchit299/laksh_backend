"""/api/audit: change history viewer (audit.read)."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.models import AuditLog, User
from app.services.common import paginate

router = APIRouter(tags=["audit"])


@router.get("/audit")
def list_audit(
    entity: str | None = None, entity_id: str | None = None, actor: int | None = None, action: str | None = None,
    edition_id: int | None = None, date_from: datetime | None = Query(None, alias="from"),
    date_to: datetime | None = Query(None, alias="to"), page: int = 1, page_size: int = Query(50, le=500),
    p: Principal = Depends(require("audit.read")), db: Session = Depends(get_db),
):
    stmt = (select(AuditLog, User.full_name).outerjoin(User, User.id == AuditLog.actor_id)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()))
    if entity:
        stmt = stmt.where(AuditLog.entity == entity)
    if entity_id:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if actor:
        stmt = stmt.where(AuditLog.actor_id == actor)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if edition_id:
        stmt = stmt.where(AuditLog.edition_id == edition_id)
    if date_from:
        stmt = stmt.where(AuditLog.created_at >= date_from)
    if date_to:
        stmt = stmt.where(AuditLog.created_at <= date_to)

    def m(row):
        a, name = row
        return {"id": a.id, "edition_id": a.edition_id, "actor_id": a.actor_id, "actor_name": name,
                "action": a.action, "entity": a.entity, "entity_id": a.entity_id, "before": a.before_json,
                "after": a.after_json, "reason": a.reason, "request_id": a.request_id, "ip": a.ip,
                "created_at": a.created_at}

    return paginate(db, stmt, page, page_size, mapper=m)
