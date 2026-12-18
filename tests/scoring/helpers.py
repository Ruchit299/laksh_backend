"""DB writers for scoring tests (direct ORM rows; independent of the entry domain)."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.models import (
    PenaltyEvent, PenaltyEventRevision, PenaltyRule, PenaltyType, ResultCell, Round, RoundCategoryConfig, TaskResultVersion,
    User,
)
from app.services.common import bump_rules


def actor(db) -> int:
    u = db.scalar(select(User).limit(1))
    if u is None:
        from tests.conftest import make_user

        u = make_user(db, "writer@test.local", roles=["SUPER_ADMIN"])
    return u.id


def set_result(db, w, enrollment, task_code, value=None, grade=None, status="OK", attempt=1):
    t = w.tasks[task_code]
    cell = db.scalar(select(ResultCell).where(ResultCell.task_id == t.id, ResultCell.enrollment_id == enrollment.id,
                                              ResultCell.attempt_no == attempt))
    if cell is None:
        cell = ResultCell(round_id=w.round.id, task_id=t.id, enrollment_id=enrollment.id, attempt_no=attempt,
                          session_id=w.session.id, current_version_no=0)
        db.add(cell)
        db.flush()
    v = TaskResultVersion(cell_id=cell.id, version_no=cell.current_version_no + 1,
                          value_num=Decimal(value) if value is not None else None, value_grade=grade, unit=t.unit,
                          status=status, change_kind="ENTRY", source="GRID", actor_id=actor(db))
    db.add(v)
    db.flush()
    cell.current_version_id, cell.current_version_no, cell.current_status = v.id, v.version_no, status
    r = db.get(Round, w.round.id)
    r.data_generation += 1
    db.commit()
    return v


def set_times(db, w, enrollment, m60, sr, vd):
    for code, v in (("M60", m60), ("SR", sr), ("VD", vd)):
        set_result(db, w, enrollment, code, v)


def penalty_type(db, w, code, effect, unit):
    pt = PenaltyType(edition_id=w.edition.id, code=code, label=code.replace("_", " ").title(), effect=effect,
                     value_unit=unit)
    db.add(pt)
    db.commit()
    return pt


def add_rule(db, w, pt, target="TASK", task_code=None, value=None, dq_scope=None):
    r = db.get(Round, w.round.id)
    bump_rules(db, r, None)
    tid = w.tasks[task_code].id if task_code else None
    rule = PenaltyRule(round_id=r.id, rule_version=r.rule_version, penalty_type_id=pt.id, target=target, task_id=tid,
                       task_key=tid or 0, value=Decimal(value) if value is not None else None, dq_scope=dq_scope)
    db.add(rule)
    db.commit()
    return rule


def confirmed_penalty(db, w, enrollment, pt, task_code=None, count=1, status="CONFIRMED"):
    ev = PenaltyEvent(round_id=w.round.id, enrollment_id=enrollment.id,
                      task_id=w.tasks[task_code].id if task_code else None, current_status=status)
    db.add(ev)
    db.flush()
    rev = PenaltyEventRevision(penalty_event_id=ev.id, revision_no=1, action="PROPOSE" if status == "PROPOSED" else "CONFIRM",
                               penalty_type_id=pt.id, count=count, status_after=status, source="COACH",
                               actor_id=actor(db))
    db.add(rev)
    db.flush()
    ev.current_revision_id, ev.current_revision_no = rev.id, 1
    db.get(Round, w.round.id).data_generation += 1
    db.commit()
    return ev


def set_cutoff(db, w, n, policy="MANUAL"):
    for c in db.scalars(select(RoundCategoryConfig).where(RoundCategoryConfig.round_id == w.round.id)):
        c.qualify_count, c.cutoff_tie_policy = n, policy
    db.commit()
