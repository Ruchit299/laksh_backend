"""Entry endpoints: grid, idempotent op batches, review ops, revision histories, review queue."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.auth.deps import require, require_any
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError, not_found
from app.domains.entry.ops import process_batch
from app.domains.entry.schemas import OpBatch
from app.models import (
    Category, College, Enrollment, GradeScale, Participant, PenaltyEvent, PenaltyEventRevision, PenaltyType, Remark,
    RemarkRevision, ResultCell, Round, RoundParticipant, SessionEntry, Task, TaskResultVersion, TestSession, User,
    Venue,
)
from app.services.common import dec_out, paginate

router = APIRouter(tags=["entry"])


def _task_out(t: Task, grades: list[GradeScale]) -> dict:
    return {"id": t.id, "code": t.code, "name": t.name, "measure": t.measure, "unit": t.unit, "better": t.better,
            "max_attempts": t.max_attempts, "attempt_policy": t.attempt_policy, "decimals": t.decimals,
            "min_valid": dec_out(t.min_valid), "max_valid": dec_out(t.max_valid),
            "counts_toward_rank": t.counts_toward_rank, "sort_order": t.sort_order,
            "grades": [{"grade": g.grade, "ordinal": g.ordinal} for g in sorted(grades, key=lambda g: g.ordinal)]}


def _round_out(r: Round) -> dict:
    return {"id": r.id, "edition_id": r.edition_id, "code": r.code, "name": r.name, "status": r.status,
            "rule_version": r.rule_version, "data_generation": r.data_generation, "calc_generation": r.calc_generation}


def _penalty_rows(db: Session, round_id: int, enrollment_ids: list[int] | None = None):
    stmt = (select(PenaltyEvent, PenaltyEventRevision)
            .join(PenaltyEventRevision, PenaltyEventRevision.id == PenaltyEvent.current_revision_id)
            .where(PenaltyEvent.round_id == round_id))
    if enrollment_ids is not None:
        stmt = stmt.where(PenaltyEvent.enrollment_id.in_(enrollment_ids or [-1]))
    return db.execute(stmt.order_by(PenaltyEvent.id)).all()


def _penalty_out(ev: PenaltyEvent, rev: PenaltyEventRevision) -> dict:
    return {"id": ev.id, "enrollment_id": ev.enrollment_id, "task_id": ev.task_id, "revision_no": ev.current_revision_no,
            "status": ev.current_status, "penalty_type_id": rev.penalty_type_id, "count": rev.count,
            "value_override": dec_out(rev.value_override), "source": rev.source, "source_text": rev.source_text,
            "reason": rev.reason, "updated_at": rev.created_at}


@router.get("/sessions/{session_id}/grid")
def grid(session_id: int, p: Principal = Depends(require_any("results.enter", "results.read")),
         db: Session = Depends(get_db)):
    s = db.get(TestSession, session_id)
    if s is None:
        raise not_found("Session")
    r = db.get(Round, s.round_id)
    scope = dict(edition_id=r.edition_id, round_id=r.id, session_id=s.id)
    if not (p.allowed("results.enter", **scope) or p.allowed("results.read", **scope)):
        raise AppError("OUT_OF_SCOPE", "Session is outside your assigned scope")
    tasks = list(db.scalars(select(Task).where(Task.round_id == r.id).order_by(Task.sort_order, Task.id)))
    grades: dict[int, list] = {}
    for g in db.scalars(select(GradeScale).where(GradeScale.task_id.in_([t.id for t in tasks] or [-1]))):
        grades.setdefault(g.task_id, []).append(g)
    rows = db.execute(
        select(SessionEntry, Enrollment, Participant, College, Category, RoundParticipant.status)
        .join(Enrollment, Enrollment.id == SessionEntry.enrollment_id)
        .join(Participant, Participant.id == Enrollment.participant_id)
        .join(College, College.id == Enrollment.college_id)
        .join(Category, Category.id == Enrollment.category_id)
        .outerjoin(RoundParticipant, (RoundParticipant.enrollment_id == Enrollment.id) & (RoundParticipant.round_id == r.id))
        .where(SessionEntry.session_id == s.id).order_by(SessionEntry.sr_no)
    ).all()
    full_read = p.allowed("results.read", **scope) and p.grant("results.read", r.edition_id) == "full"
    visible = [x for x in rows if full_read or p.category_allowed("results.enter", r.edition_id, x[1].category_id)
               or p.category_allowed("results.read", r.edition_id, x[1].category_id)]
    eids = [x[1].id for x in visible]
    cells: dict[int, list] = {}
    for c, v in db.execute(select(ResultCell, TaskResultVersion)
                           .outerjoin(TaskResultVersion, TaskResultVersion.id == ResultCell.current_version_id)
                           .where(ResultCell.round_id == r.id, ResultCell.enrollment_id.in_(eids or [-1]))):
        cells.setdefault(c.enrollment_id, []).append({
            "task_id": c.task_id, "attempt_no": c.attempt_no, "cell_id": c.id, "version_no": c.current_version_no,
            "value": dec_out(v.value_num) if v else None, "grade": v.value_grade if v else None,
            "status": v.status if v else None})
    pens: dict[int, list] = {}
    for ev, rev in _penalty_rows(db, r.id, eids):
        pens.setdefault(ev.enrollment_id, []).append(_penalty_out(ev, rev))
    rems: dict[int, list] = {}
    for rm, rev in db.execute(select(Remark, RemarkRevision)
                              .join(RemarkRevision, RemarkRevision.id == Remark.current_revision_id)
                              .where(Remark.round_id == r.id, Remark.enrollment_id.in_(eids or [-1]))):
        rems.setdefault(rm.enrollment_id, []).append({"id": rm.id, "task_id": rm.task_id, "revision_no": rm.current_revision_no,
                                                      "status": rm.current_status, "kind": rev.kind, "body": rev.body})
    venue = db.get(Venue, s.venue_id)
    ptypes = db.scalars(select(PenaltyType).where(PenaltyType.edition_id == r.edition_id).order_by(PenaltyType.code))
    return {
        "session": {"id": s.id, "round_id": s.round_id, "venue_id": s.venue_id, "venue_name": venue.name if venue else None,
                    "session_date": s.session_date, "slot_label": s.slot_label, "status": s.status},
        "round": _round_out(r),
        "tasks": [_task_out(t, grades.get(t.id, [])) for t in tasks],
        "penalty_types": [{"id": t.id, "code": t.code, "label": t.label, "effect": t.effect, "value_unit": t.value_unit}
                          for t in ptypes],
        "rows": [{
            "enrollment_id": e.id, "sr_no": se.sr_no, "registration_no": e.registration_no, "full_name": pa.full_name,
            "gender": pa.gender, "college_name": co.name, "category_id": ca.id, "category_code": ca.code,
            "category_name": ca.name, "enrollment_status": e.status, "round_status": rp_status,
            "cells": cells.get(e.id, []), "penalties": pens.get(e.id, []), "remarks": rems.get(e.id, []),
        } for se, e, pa, co, ca, rp_status in visible],
        "permissions": {
            "can_enter": p.allowed("results.enter", **scope) and r.status == "OPEN",
            "can_correct": p.allowed("results.correct", **scope) and r.status in ("ENTRY_CLOSED", "UNDER_REVIEW", "APPROVED"),
            "can_remark": p.allowed("remarks.write", **scope) and r.status != "LOCKED",
        },
    }


@router.post("/sessions/{session_id}/ops")
def session_ops(session_id: int, batch: OpBatch, p: Principal = Depends(require("results.enter")),
                db: Session = Depends(get_db)):
    return process_batch(db, p, batch, mode="ENTRY", session_id=session_id)


@router.post("/rounds/{round_id}/review/ops")
def review_ops(round_id: int, batch: OpBatch, p: Principal = Depends(require("penalties.review")),
               db: Session = Depends(get_db)):
    return process_batch(db, p, batch, mode="REVIEW", round_id=round_id)


def _check_read(p: Principal, db: Session, round_id: int, session_id: int | None = None) -> Round:
    r = db.get(Round, round_id)
    if r is None:
        raise not_found("Round")
    if not (p.allowed("results.read", edition_id=r.edition_id, round_id=r.id, session_id=session_id)
            or p.allowed("penalties.review", edition_id=r.edition_id, round_id=r.id)):
        raise AppError("OUT_OF_SCOPE", "Outside your assigned scope")
    return r


@router.get("/result-cells/{cell_id}/versions")
def cell_versions(cell_id: int, p: Principal = Depends(require("results.read")), db: Session = Depends(get_db)):
    c = db.get(ResultCell, cell_id)
    if c is None:
        raise not_found("Result cell")
    _check_read(p, db, c.round_id, c.session_id)
    rows = db.execute(select(TaskResultVersion, User.full_name).join(User, User.id == TaskResultVersion.actor_id)
                      .where(TaskResultVersion.cell_id == c.id).order_by(TaskResultVersion.version_no)).all()
    return {"cell": {"id": c.id, "task_id": c.task_id, "enrollment_id": c.enrollment_id, "attempt_no": c.attempt_no,
                     "current_version_no": c.current_version_no},
            "versions": [{"id": v.id, "version_no": v.version_no, "value": dec_out(v.value_num), "grade": v.value_grade,
                          "unit": v.unit, "status": v.status, "change_kind": v.change_kind, "reason": v.reason,
                          "source": v.source, "import_batch_id": v.import_batch_id, "actor_id": v.actor_id,
                          "actor_name": name, "created_at": v.created_at} for v, name in rows]}


@router.get("/rounds/{round_id}/penalty-events")
def penalty_queue(round_id: int, status: str | None = None, category_id: int | None = None, task_id: int | None = None,
                  enrollment_id: int | None = None, page: int = 1, page_size: int = Query(50, le=500),
                  p: Principal = Depends(require_any("penalties.review", "results.read")), db: Session = Depends(get_db)):
    r = _check_read(p, db, round_id)
    perm = "penalties.review" if p.has("penalties.review") else "results.read"
    scope_rows = p.scoped_rows(perm, r.edition_id)
    stmt = (select(PenaltyEvent, PenaltyEventRevision, Enrollment, Participant, Category, PenaltyType, Task)
            .join(PenaltyEventRevision, PenaltyEventRevision.id == PenaltyEvent.current_revision_id)
            .join(Enrollment, Enrollment.id == PenaltyEvent.enrollment_id)
            .join(Participant, Participant.id == Enrollment.participant_id)
            .join(Category, Category.id == Enrollment.category_id)
            .join(PenaltyType, PenaltyType.id == PenaltyEventRevision.penalty_type_id)
            .outerjoin(Task, Task.id == PenaltyEvent.task_id)
            .where(PenaltyEvent.round_id == r.id).order_by(Category.sort_order, Enrollment.registration_no, PenaltyEvent.id))
    if scope_rows is not None:
        cats = {s.category_id for s in scope_rows if s.round_id in (None, r.id)}
        if not cats:
            raise AppError("OUT_OF_SCOPE", "Outside your assigned scope")
        if None not in cats:
            stmt = stmt.where(Enrollment.category_id.in_(cats))
    if status:
        stmt = stmt.where(PenaltyEvent.current_status == status)
    if category_id:
        stmt = stmt.where(Enrollment.category_id == category_id)
    if task_id:
        stmt = stmt.where(PenaltyEvent.task_id == task_id)
    if enrollment_id:
        stmt = stmt.where(PenaltyEvent.enrollment_id == enrollment_id)
    res = paginate(db, stmt, page, page_size, mapper=lambda row: row)
    values: dict[tuple, list] = {}
    keys = [(row[0].enrollment_id, row[0].task_id) for row in res["items"] if row[0].task_id]
    if keys:
        V = aliased(TaskResultVersion)
        for c, v in db.execute(select(ResultCell, V).outerjoin(V, V.id == ResultCell.current_version_id).where(
                ResultCell.round_id == r.id, ResultCell.enrollment_id.in_({k[0] for k in keys}),
                ResultCell.task_id.in_({k[1] for k in keys}))):
            values.setdefault((c.enrollment_id, c.task_id), []).append(
                {"attempt_no": c.attempt_no, "value": dec_out(v.value_num) if v else None,
                 "grade": v.value_grade if v else None, "status": v.status if v else None})
    items = []
    for ev, rev, e, pa, ca, pt, t in res["items"]:
        items.append({**_penalty_out(ev, rev), "registration_no": e.registration_no, "full_name": pa.full_name,
                      "category_id": ca.id, "category_code": ca.code, "category_name": ca.name,
                      "task_code": t.code if t else None, "task_name": t.name if t else None,
                      "task_unit": t.unit if t else None, "penalty_code": pt.code, "penalty_label": pt.label,
                      "effect": pt.effect, "value_unit": pt.value_unit,
                      "task_values": sorted(values.get((ev.enrollment_id, ev.task_id), []), key=lambda x: x["attempt_no"])})
    res["items"] = items
    res["round"] = _round_out(r)
    return res


@router.get("/penalty-events/{event_id}/revisions")
def penalty_revisions(event_id: int, p: Principal = Depends(require_any("results.read", "penalties.review")),
                      db: Session = Depends(get_db)):
    ev = db.get(PenaltyEvent, event_id)
    if ev is None:
        raise not_found("Penalty event")
    _check_read(p, db, ev.round_id)
    rows = db.execute(select(PenaltyEventRevision, User.full_name, PenaltyType.code, PenaltyType.label)
                      .join(User, User.id == PenaltyEventRevision.actor_id)
                      .join(PenaltyType, PenaltyType.id == PenaltyEventRevision.penalty_type_id)
                      .where(PenaltyEventRevision.penalty_event_id == ev.id)
                      .order_by(PenaltyEventRevision.revision_no)).all()
    return {"event": {"id": ev.id, "round_id": ev.round_id, "enrollment_id": ev.enrollment_id, "task_id": ev.task_id,
                      "current_revision_no": ev.current_revision_no, "current_status": ev.current_status},
            "revisions": [{"id": v.id, "revision_no": v.revision_no, "action": v.action, "penalty_type_id": v.penalty_type_id,
                           "penalty_code": code, "penalty_label": label, "count": v.count,
                           "value_override": dec_out(v.value_override), "status_after": v.status_after, "source": v.source,
                           "source_text": v.source_text, "reason": v.reason, "import_batch_id": v.import_batch_id,
                           "actor_id": v.actor_id, "actor_name": name, "created_at": v.created_at}
                          for v, name, code, label in rows]}


@router.get("/rounds/{round_id}/remarks")
def list_remarks(round_id: int, enrollment_id: int | None = None, include_withdrawn: bool = False,
                 p: Principal = Depends(require("results.read")), db: Session = Depends(get_db)):
    r = _check_read(p, db, round_id)
    stmt = (select(Remark, RemarkRevision, User.full_name)
            .join(RemarkRevision, RemarkRevision.id == Remark.current_revision_id)
            .join(User, User.id == RemarkRevision.actor_id)
            .where(Remark.round_id == r.id).order_by(Remark.created_at.desc(), Remark.id.desc()))
    if enrollment_id:
        stmt = stmt.where(Remark.enrollment_id == enrollment_id)
    if not include_withdrawn:
        stmt = stmt.where(Remark.current_status == "ACTIVE")
    return [{"id": rm.id, "enrollment_id": rm.enrollment_id, "task_id": rm.task_id, "revision_no": rm.current_revision_no,
             "status": rm.current_status, "kind": rev.kind, "body": rev.body, "updated_by": name,
             "updated_at": rev.created_at, "created_at": rm.created_at} for rm, rev, name in db.execute(stmt).all()]


@router.get("/remarks/{remark_id}/revisions")
def remark_revisions(remark_id: int, p: Principal = Depends(require("results.read")), db: Session = Depends(get_db)):
    rm = db.get(Remark, remark_id)
    if rm is None:
        raise not_found("Remark")
    _check_read(p, db, rm.round_id)
    rows = db.execute(select(RemarkRevision, User.full_name).join(User, User.id == RemarkRevision.actor_id)
                      .where(RemarkRevision.remark_id == rm.id).order_by(RemarkRevision.revision_no)).all()
    return {"remark": {"id": rm.id, "round_id": rm.round_id, "enrollment_id": rm.enrollment_id, "task_id": rm.task_id,
                       "current_revision_no": rm.current_revision_no, "current_status": rm.current_status},
            "revisions": [{"id": v.id, "revision_no": v.revision_no, "action": v.action, "kind": v.kind, "body": v.body,
                           "status_after": v.status_after, "reason": v.reason, "actor_id": v.actor_id,
                           "actor_name": name, "created_at": v.created_at} for v, name in rows]}
