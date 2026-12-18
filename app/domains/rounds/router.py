"""/api rounds, tasks, grade scales, category rules, lifecycle and participant seeding."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.rounds import service as svc
from app.domains.rounds.schemas import (
    CategoryRulesIn, GradesIn, ReasonIn, RoundIn, RoundPatch, TaskIn, TaskPatch,
)
from app.models import GradeScale, Round, Task, TaskCategoryRule
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, edition_writable, get_or_404, lock_round, touch

router = APIRouter(tags=["rounds"])
MANAGE = require("rounds.manage")
READ = require("dashboard.read")


# ---------------------------------------------------------------------- rounds
@router.get("/editions/{edition_id}/rounds")
def list_rounds(edition_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    rounds = db.scalars(select(Round).where(Round.edition_id == edition_id).order_by(Round.seq)).all()
    return [svc.round_summary(r) for r in rounds]


@router.post("/editions/{edition_id}/rounds", status_code=201)
def create_round(edition_id: int, body: RoundIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    edition_writable(db, edition_id)
    p.check("rounds.manage", edition_id=edition_id)
    code = body.code.upper()
    if db.scalar(select(Round.id).where(Round.edition_id == edition_id, Round.seq == body.seq)):
        raise AppError("DUPLICATE", f"Round sequence {body.seq} already exists")
    if db.scalar(select(Round.id).where(Round.edition_id == edition_id, Round.code == code)):
        raise AppError("DUPLICATE", f"Round code {code} already exists")
    r = Round(edition_id=edition_id, seq=body.seq, code=code, name=body.name.strip(), kind=body.kind, status="DRAFT",
              rule_version=0, data_generation=0, calc_generation=-1, calc_rule_version=-1, created_by=p.user_id)
    db.add(r)
    db.flush()
    svc.ensure_category_configs(db, r)
    audit(db, p.user_id, "CREATE", "round", r.id, after=snapshot(r), edition_id=edition_id)
    db.commit()
    return svc.round_out(db, r)


@router.get("/rounds/{round_id}")
def get_round(round_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    return svc.round_out(db, get_or_404(db, Round, round_id, "Round"))


@router.patch("/rounds/{round_id}")
def patch_round(round_id: int, body: RoundPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id)
    svc.ensure_not_locked(r)
    check_row_version(r, body.row_version)
    before = snapshot(r)
    structural = False
    if body.seq is not None and body.seq != r.seq:
        if db.scalar(select(Round.id).where(Round.edition_id == r.edition_id, Round.seq == body.seq)):
            raise AppError("DUPLICATE", f"Round sequence {body.seq} already exists")
        r.seq, structural = body.seq, True
    if body.code is not None and body.code.upper() != r.code:
        code = body.code.upper()
        if db.scalar(select(Round.id).where(Round.edition_id == r.edition_id, Round.code == code)):
            raise AppError("DUPLICATE", f"Round code {code} already exists")
        r.code = code
    if body.kind is not None and body.kind != r.kind:
        r.kind, structural = body.kind, True
    if body.name is not None:
        r.name = body.name.strip()
    if structural:
        svc.config_change(db, r, p, body.reason, "round settings changed")
    touch(r, p.user_id)
    audit(db, p.user_id, "UPDATE", "round", r.id, before=before, after=snapshot(r), reason=body.reason,
          edition_id=r.edition_id)
    db.commit()
    return svc.round_out(db, r)


def _lifecycle(action: str):
    def endpoint(round_id: int, body: ReasonIn | None = None, p: Principal = Depends(MANAGE),
                 db: Session = Depends(get_db)):
        r = svc.transition(db, p, round_id, action, body.reason if body else None)
        return svc.round_out(db, r)

    endpoint.__name__ = f"round_{action.replace('-', '_')}"
    return endpoint


for _action in svc.TRANSITIONS:
    router.add_api_route(f"/rounds/{{round_id}}/{_action}", _lifecycle(_action), methods=["POST"])


@router.post("/rounds/{round_id}/seed-participants")
def seed_participants(round_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    return {"added": svc.seed_participants(db, p, round_id)}


# ---------------------------------------------------------------------- tasks
@router.get("/rounds/{round_id}/tasks")
def list_tasks(round_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    get_or_404(db, Round, round_id, "Round")
    tasks = db.scalars(select(Task).where(Task.round_id == round_id).order_by(Task.sort_order, Task.id)).all()
    return [svc.task_out(db, t) for t in tasks]


@router.post("/rounds/{round_id}/tasks", status_code=201)
def create_task(round_id: int, body: TaskIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id)
    svc.check_measure_unit(body.measure, body.unit)
    svc.check_range(body.min_valid, body.max_valid)
    code = body.code.upper()
    if db.scalar(select(Task.id).where(Task.round_id == r.id, Task.code == code)):
        raise AppError("DUPLICATE", f"Task code {code} already exists in this round")
    svc.config_change(db, r, p, body.reason, f"task {code} added")
    data = body.model_dump(exclude={"reason", "code"})
    t = Task(round_id=r.id, code=code, created_by=p.user_id, **data)
    db.add(t)
    db.flush()
    audit(db, p.user_id, "CREATE", "task", t.id, after=snapshot(t), reason=body.reason, edition_id=r.edition_id)
    db.commit()
    return svc.task_out(db, t)


def _task_and_round(db: Session, p: Principal, task_id: int) -> tuple[Task, Round]:
    t = get_or_404(db, Task, task_id, "Task")
    r = lock_round(db, t.round_id)
    p.check("rounds.manage", edition_id=r.edition_id)
    return t, r


@router.patch("/tasks/{task_id}")
def patch_task(task_id: int, body: TaskPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    t, r = _task_and_round(db, p, task_id)
    svc.ensure_not_locked(r)
    check_row_version(t, body.row_version)
    before = snapshot(t)
    measure = body.measure or t.measure
    unit = body.unit or t.unit
    better = body.better or t.better
    if (measure, unit, better) != (t.measure, t.unit, t.better) and svc.task_has_results(db, t.id):
        raise AppError("BUSINESS_RULE", "Measure, unit and direction are frozen once results exist")
    svc.check_measure_unit(measure, unit)
    if body.code and body.code.upper() != t.code:
        if db.scalar(select(Task.id).where(Task.round_id == r.id, Task.code == body.code.upper())):
            raise AppError("DUPLICATE", "Task code already exists in this round")
        t.code = body.code.upper()
    t.measure, t.unit, t.better = measure, unit, better
    for f in ("name", "max_attempts", "attempt_policy", "decimals", "counts_toward_rank", "sort_order"):
        v = getattr(body, f)
        if v is not None:
            setattr(t, f, v)
    if body.clear_valid_range:
        t.min_valid = t.max_valid = None
    if body.min_valid is not None:
        t.min_valid = body.min_valid
    if body.max_valid is not None:
        t.max_valid = body.max_valid
    svc.check_range(t.min_valid, t.max_valid)
    if measure != "GRADE" and before["measure"] == "GRADE":
        db.execute(delete(GradeScale).where(GradeScale.task_id == t.id))
    svc.config_change(db, r, p, body.reason, f"task {t.code} changed")
    touch(t, p.user_id)
    audit(db, p.user_id, "UPDATE", "task", t.id, before=before, after=snapshot(t), reason=body.reason,
          edition_id=r.edition_id)
    db.commit()
    return svc.task_out(db, t)


@router.delete("/tasks/{task_id}")
def delete_task(task_id: int, reason: str | None = Query(None, max_length=500), p: Principal = Depends(MANAGE),
                db: Session = Depends(get_db)):
    t, r = _task_and_round(db, p, task_id)
    svc.ensure_not_locked(r)
    if svc.task_has_results(db, t.id):
        raise AppError("IN_USE", "Task has results and cannot be deleted")
    uses = svc.task_in_use(db, t)
    if uses:
        raise AppError("IN_USE", f"Task is referenced by {', '.join(uses)}", {"uses": uses})
    before = snapshot(t)
    db.execute(delete(GradeScale).where(GradeScale.task_id == t.id))
    db.execute(delete(TaskCategoryRule).where(TaskCategoryRule.task_id == t.id))
    db.delete(t)
    svc.config_change(db, r, p, reason, f"task {before['code']} deleted")
    audit(db, p.user_id, "DELETE", "task", task_id, before=before, reason=reason, edition_id=r.edition_id)
    db.commit()
    return {"ok": True}


@router.put("/tasks/{task_id}/grades")
def put_grades(task_id: int, body: GradesIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    t, r = _task_and_round(db, p, task_id)
    svc.ensure_not_locked(r)
    before = svc.task_out(db, t)["grades"]
    svc.replace_grades(db, t, body.grades)
    svc.config_change(db, r, p, body.reason, f"grades of {t.code} changed")
    db.flush()
    out = svc.task_out(db, t)
    audit(db, p.user_id, "SET_GRADES", "task", t.id, before=before, after=out["grades"], reason=body.reason,
          edition_id=r.edition_id)
    db.commit()
    return out


@router.put("/tasks/{task_id}/category-rules")
def put_category_rules(task_id: int, body: CategoryRulesIn, p: Principal = Depends(MANAGE),
                       db: Session = Depends(get_db)):
    t, r = _task_and_round(db, p, task_id)
    svc.ensure_not_locked(r)
    before = svc.task_out(db, t)["category_rules"]
    svc.replace_category_rules(db, t, r, body.rules)
    svc.config_change(db, r, p, body.reason, f"category rules of {t.code} changed")
    db.flush()
    out = svc.task_out(db, t)
    audit(db, p.user_id, "SET_CATEGORY_RULES", "task", t.id, before=before, after=out["category_rules"],
          reason=body.reason, edition_id=r.edition_id)
    db.commit()
    return out
