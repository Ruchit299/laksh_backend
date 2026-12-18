"""Audit writer: one row in the same transaction as the change it records."""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.context import client_ip_var, request_id_var
from app.models import AuditLog

_HIDDEN = {"password_hash", "token_hash", "csrf_hash", "qr_token"}


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def snapshot(obj: Any, fields: list[str] | None = None) -> dict | None:
    if obj is None:
        return None
    cols = [c.key for c in sa_inspect(obj).mapper.column_attrs]
    out = {}
    for c in cols:
        if c in _HIDDEN or (fields and c not in fields):
            continue
        out[c] = _jsonable(getattr(obj, c))
    return out


def audit(
    db: Session,
    actor_id: int | None,
    action: str,
    entity: str,
    entity_id: Any = None,
    *,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
    edition_id: int | None = None,
) -> AuditLog:
    row = AuditLog(
        edition_id=edition_id,
        actor_id=actor_id,
        action=action,
        entity=entity,
        entity_id=None if entity_id is None else str(entity_id),
        before_json=_jsonable(before) if before is not None else None,
        after_json=_jsonable(after) if after is not None else None,
        reason=reason,
        request_id=request_id_var.get(),
        ip=client_ip_var.get(),
    )
    json.dumps(row.before_json), json.dumps(row.after_json)  # fail fast on non-serialisable data
    db.add(row)
    return row
