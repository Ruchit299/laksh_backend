"""/api penalty types (catalogue) and penalty aliases. Penalty VALUES live in penalty rules (scoring domain)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.deps import require, require_any
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.models import PenaltyAlias, PenaltyEventRevision, PenaltyRule, PenaltyType, Round, Task
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, edition_writable, get_or_404, norm, touch

router = APIRouter(tags=["penalties"])
MANAGE = require("rounds.manage")
READ = require_any("rounds.manage", "results.enter", "penalties.review", "results.read", "results.import")

EFFECT_UNIT = {"ADD_TIME": "SECONDS", "SUBTRACT_POINTS": "POINTS", "PERCENT_REDUCTION": "PERCENT", "DISQUALIFY": "NONE"}
EFFECT_PATTERN = "^(ADD_TIME|SUBTRACT_POINTS|PERCENT_REDUCTION|DISQUALIFY)$"


class PenaltyTypeIn(TrimmedModel):
    edition_id: int
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    label: str = Field(min_length=2, max_length=120)
    effect: str = Field(pattern=EFFECT_PATTERN)


class PenaltyTypePatch(TrimmedModel):
    code: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    label: str | None = Field(default=None, min_length=2, max_length=120)
    effect: str | None = Field(default=None, pattern=EFFECT_PATTERN)
    row_version: int | None = None


class AliasIn(TrimmedModel):
    edition_id: int
    penalty_type_id: int
    alias: str = Field(min_length=1, max_length=120)
    task_hint_id: int | None = None


def type_in_use(db: Session, type_id: int) -> bool:
    return bool(
        db.scalar(select(func.count()).select_from(PenaltyRule).where(PenaltyRule.penalty_type_id == type_id))
        or db.scalar(select(func.count()).select_from(PenaltyEventRevision)
                     .where(PenaltyEventRevision.penalty_type_id == type_id))
    )


def type_out(db: Session, t: PenaltyType) -> dict:
    return {"id": t.id, "edition_id": t.edition_id, "code": t.code, "label": t.label, "effect": t.effect,
            "value_unit": t.value_unit, "row_version": t.row_version, "in_use": type_in_use(db, t.id)}


def alias_out(a: PenaltyAlias, t: PenaltyType | None = None) -> dict:
    return {"id": a.id, "edition_id": a.edition_id, "penalty_type_id": a.penalty_type_id, "alias": a.alias,
            "alias_norm": a.alias_norm, "task_hint_id": a.task_hint_id,
            "penalty_type_code": t.code if t else None}


@router.get("/penalty-types")
def list_types(edition_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    rows = db.scalars(select(PenaltyType).where(PenaltyType.edition_id == edition_id).order_by(PenaltyType.code))
    return [type_out(db, t) for t in rows]


@router.post("/penalty-types", status_code=201)
def create_type(body: PenaltyTypeIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    edition_writable(db, body.edition_id)
    p.check("rounds.manage", edition_id=body.edition_id)
    code = body.code.upper()
    if db.scalar(select(PenaltyType.id).where(PenaltyType.edition_id == body.edition_id, PenaltyType.code == code)):
        raise AppError("DUPLICATE", f"Penalty type {code} already exists")
    t = PenaltyType(edition_id=body.edition_id, code=code, label=body.label.strip(), effect=body.effect,
                    value_unit=EFFECT_UNIT[body.effect], created_by=p.user_id)
    db.add(t)
    db.flush()
    audit(db, p.user_id, "CREATE", "penalty_type", t.id, after=snapshot(t), edition_id=t.edition_id)
    db.commit()
    return type_out(db, t)


@router.patch("/penalty-types/{type_id}")
def patch_type(type_id: int, body: PenaltyTypePatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    t = get_or_404(db, PenaltyType, type_id, "Penalty type")
    edition_writable(db, t.edition_id)
    p.check("rounds.manage", edition_id=t.edition_id)
    check_row_version(t, body.row_version)
    before = snapshot(t)
    if body.effect and body.effect != t.effect:
        if type_in_use(db, t.id):
            raise AppError("BUSINESS_RULE", "The effect of a penalty type cannot change after it has been used")
        t.effect, t.value_unit = body.effect, EFFECT_UNIT[body.effect]
    if body.code and body.code.upper() != t.code:
        if db.scalar(select(PenaltyType.id).where(PenaltyType.edition_id == t.edition_id,
                                                  PenaltyType.code == body.code.upper())):
            raise AppError("DUPLICATE", "Penalty type code already exists")
        t.code = body.code.upper()
    if body.label:
        t.label = body.label.strip()
    touch(t, p.user_id)
    audit(db, p.user_id, "UPDATE", "penalty_type", t.id, before=before, after=snapshot(t), edition_id=t.edition_id)
    db.commit()
    return type_out(db, t)


@router.get("/penalty-aliases")
def list_aliases(edition_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    rows = db.execute(select(PenaltyAlias, PenaltyType).join(PenaltyType, PenaltyType.id == PenaltyAlias.penalty_type_id)
                      .where(PenaltyAlias.edition_id == edition_id).order_by(PenaltyAlias.alias_norm)).all()
    return [alias_out(a, t) for a, t in rows]


@router.post("/penalty-aliases", status_code=201)
def create_alias(body: AliasIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    edition_writable(db, body.edition_id)
    p.check("rounds.manage", edition_id=body.edition_id)
    t = get_or_404(db, PenaltyType, body.penalty_type_id, "Penalty type")
    if t.edition_id != body.edition_id:
        raise AppError("VALIDATION_FAILED", "Penalty type belongs to another edition")
    if body.task_hint_id:
        task = get_or_404(db, Task, body.task_hint_id, "Task")
        if db.get(Round, task.round_id).edition_id != body.edition_id:
            raise AppError("VALIDATION_FAILED", "Task belongs to another edition")
    a_norm = norm(body.alias)
    if not a_norm:
        raise AppError("VALIDATION_FAILED", "Alias is empty")
    if db.scalar(select(PenaltyAlias.id).where(PenaltyAlias.edition_id == body.edition_id,
                                               PenaltyAlias.alias_norm == a_norm)):
        raise AppError("DUPLICATE", f"Alias '{body.alias}' already exists")
    a = PenaltyAlias(edition_id=body.edition_id, penalty_type_id=t.id, alias=body.alias.strip(), alias_norm=a_norm,
                     task_hint_id=body.task_hint_id, created_by=p.user_id)
    db.add(a)
    db.flush()
    audit(db, p.user_id, "CREATE", "penalty_alias", a.id, after=snapshot(a), edition_id=a.edition_id)
    db.commit()
    return alias_out(a, t)


@router.delete("/penalty-aliases/{alias_id}")
def delete_alias(alias_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    a = get_or_404(db, PenaltyAlias, alias_id, "Alias")
    edition_writable(db, a.edition_id)
    p.check("rounds.manage", edition_id=a.edition_id)
    before = snapshot(a)
    db.delete(a)
    audit(db, p.user_id, "DELETE", "penalty_alias", alias_id, before=before, edition_id=before["edition_id"])
    db.commit()
    return {"ok": True}
