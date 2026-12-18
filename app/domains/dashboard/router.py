"""/api/dashboard/* (F15) and /api/editions/{id}/leaderboard (polled, ETag)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError, not_found
from app.models import (
    AuditLog, CalcResult, Category, College, Edition, Enrollment, ImportBatch, Participant, PenaltyEvent, Ranking,
    ResultCell, Round, RoundParticipant, ScoringProfile, SessionEntry, Task, TestSession, User, Venue,
)
from app.models.base import utcnow
from app.services.common import dec_out

router = APIRouter(tags=["dashboard"])
DONE = ("OK", "FOUL", "DNS", "DNF", "DQ")
ACTIVE_RP = ("ELIGIBLE", "QUALIFIED", "ELIMINATED", "HELD")


def _edition(db: Session, edition_id: int | None) -> Edition:
    if edition_id:
        ed = db.get(Edition, edition_id)
    else:
        ed = db.scalars(select(Edition).where(Edition.status == "ACTIVE").order_by(Edition.season_no.desc())).first() \
            or db.scalars(select(Edition).order_by(Edition.season_no.desc())).first()
    if ed is None:
        raise not_found("Edition")
    return ed


def ranking_task_ids(db: Session, r: Round) -> list[int]:
    prof = db.scalars(select(ScoringProfile).where(ScoringProfile.round_id == r.id)
                      .order_by(ScoringProfile.version.desc())).first()
    ids = list(prof.ranking_task_ids or []) if prof else []
    if not ids:
        ids = list(db.scalars(select(Task.id).where(Task.round_id == r.id, Task.counts_toward_rank.is_(True))))
    return ids


def stale(r: Round) -> bool:
    return r.calc_generation != r.data_generation or r.calc_rule_version != r.rule_version


def _complete_counts(db: Session, r: Round, ids: list[int]) -> dict[int, int]:
    """enrollment_id -> number of ranking tasks with a current entered value (attempt-independent)."""
    if not ids:
        return {}
    q = (select(ResultCell.enrollment_id, func.count(func.distinct(ResultCell.task_id)))
         .where(ResultCell.round_id == r.id, ResultCell.task_id.in_(ids), ResultCell.current_status.in_(DONE))
         .group_by(ResultCell.enrollment_id))
    return {e: n for e, n in db.execute(q)}


@router.get("/dashboard/summary")
def summary(edition_id: int | None = None, p: Principal = Depends(require("dashboard.read")),
            db: Session = Depends(get_db)):
    ed = _edition(db, edition_id)
    cats = list(db.scalars(select(Category).where(Category.edition_id == ed.id).order_by(Category.sort_order)))
    per_cat = dict(db.execute(select(Enrollment.category_id, func.count()).where(
        Enrollment.edition_id == ed.id, Enrollment.status.in_(("REGISTERED", "ACTIVE"))).group_by(Enrollment.category_id)).all())
    by_status = dict(db.execute(select(Enrollment.status, func.count()).where(Enrollment.edition_id == ed.id)
                                .group_by(Enrollment.status)).all())
    rounds = []
    proposed_total = 0
    for r in db.scalars(select(Round).where(Round.edition_id == ed.id).order_by(Round.seq)):
        ids = ranking_task_ids(db, r)
        participants = db.scalar(select(func.count()).select_from(RoundParticipant).where(
            RoundParticipant.round_id == r.id, RoundParticipant.status.in_(ACTIVE_RP))) or 0
        done = sum(_complete_counts(db, r, ids).values())
        expected = participants * len(ids)
        proposed = db.scalar(select(func.count()).select_from(PenaltyEvent).where(
            PenaltyEvent.round_id == r.id, PenaltyEvent.current_status == "PROPOSED")) or 0
        proposed_total += proposed
        rounds.append({"id": r.id, "seq": r.seq, "code": r.code, "name": r.name, "status": r.status,
                       "participants": participants, "ranking_tasks": len(ids), "cells_entered": done,
                       "cells_expected": expected, "progress": round(done / expected, 4) if expected else 0.0,
                       "proposed_penalties": proposed, "calc_stale": stale(r), "calc_generation": r.calc_generation,
                       "data_generation": r.data_generation})
    pending = db.scalar(select(func.count()).select_from(ImportBatch).where(
        ImportBatch.edition_id == ed.id, ImportBatch.status == "VALIDATED")) or 0
    try:
        from app.domains.files.service import usage_info

        u = usage_info(db)
        storage = {"ratio": u["ratio"], "warning_level": u["warning_level"], "uploads_blocked": u["uploads_blocked"]}
    except Exception:  # noqa: BLE001 - dashboard must render even if storage accounting fails
        storage = None
    return {
        "edition": {"id": ed.id, "name": ed.name, "season_no": ed.season_no, "status": ed.status},
        "participants_total": sum(per_cat.values()),
        "participants_by_category": [{"category_id": c.id, "code": c.code, "name": c.name, "count": per_cat.get(c.id, 0)}
                                     for c in cats],
        "enrollments_by_status": by_status,
        "rounds": rounds,
        "proposed_penalties": proposed_total,
        "imports_pending": pending,
        "storage": storage,
        "generated_at": utcnow(),
    }


@router.get("/dashboard/progress")
def progress(round_id: int, p: Principal = Depends(require("dashboard.read")), db: Session = Depends(get_db)):
    r = db.get(Round, round_id)
    if r is None:
        raise not_found("Round")
    ids = ranking_task_ids(db, r)
    done = _complete_counts(db, r, ids)
    sessions = []
    q = (select(TestSession, Venue.name).join(Venue, Venue.id == TestSession.venue_id)
         .where(TestSession.round_id == r.id).order_by(TestSession.session_date, TestSession.slot_label))
    for s, venue in db.execute(q):
        members = list(db.scalars(select(SessionEntry.enrollment_id).where(SessionEntry.session_id == s.id)))
        complete = sum(1 for e in members if ids and done.get(e, 0) >= len(ids))
        started = sum(1 for e in members if done.get(e, 0) > 0)
        sessions.append({"session_id": s.id, "venue": venue, "date": s.session_date, "slot": s.slot_label,
                         "status": s.status, "assigned": len(members), "started": started, "complete": complete,
                         "percent": round(100 * complete / len(members), 1) if members else 0.0})
    return {"round": {"id": r.id, "code": r.code, "name": r.name, "status": r.status}, "ranking_tasks": len(ids),
            "sessions": sessions}


@router.get("/dashboard/activity")
def activity(edition_id: int | None = None, limit: int = 50, p: Principal = Depends(require("dashboard.read")),
             db: Session = Depends(get_db)):
    limit = min(max(limit, 1), 100)
    stmt = (select(AuditLog, User.full_name).outerjoin(User, User.id == AuditLog.actor_id)
            .where(AuditLog.action.not_in(("LOGIN", "LOGOUT", "LOCKOUT")))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit))
    if edition_id:
        stmt = stmt.where(AuditLog.edition_id == edition_id)
    return [{"id": a.id, "action": a.action, "entity": a.entity, "entity_id": a.entity_id, "actor_name": name,
             "created_at": a.created_at} for a, name in db.execute(stmt)]


@router.get("/editions/{edition_id}/leaderboard")
def leaderboard(edition_id: int, request: Request, response: Response, round_id: int | None = None,
                category_id: int | None = None, limit: int = 50,
                p: Principal = Depends(require("leaderboard.read")), db: Session = Depends(get_db)):
    ed = db.get(Edition, edition_id)
    if ed is None:
        raise not_found("Edition")
    if round_id:
        r = db.get(Round, round_id)
        if r is None or r.edition_id != ed.id:
            raise not_found("Round")
    else:
        rounds = list(db.scalars(select(Round).where(Round.edition_id == ed.id, Round.status != "DRAFT")
                                 .order_by(Round.seq.desc())))
        r = next((x for x in rounds if x.calc_generation >= 0), rounds[0] if rounds else None)
    from app.domains.admin.router import read_settings

    refresh = read_settings(db)["leaderboard_refresh_seconds"]
    if r is None:
        return {"edition_id": ed.id, "round": None, "categories": [], "refresh_seconds": refresh,
                "provisional": True, "stale": False, "generated_at": utcnow()}
    etag = f'W/"{r.id}-{r.calc_generation}-{r.rule_version}-{r.status}-{category_id or 0}-{limit}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    for k, v in headers.items():
        response.headers[k] = v
    limit = min(max(limit, 1), 500)
    cats = list(db.scalars(select(Category).where(Category.edition_id == ed.id).order_by(Category.sort_order)))
    if category_id:
        cats = [c for c in cats if c.id == category_id]
    q = (select(Ranking, CalcResult, Enrollment.registration_no, Participant.full_name, College.name)
         .join(CalcResult, (CalcResult.round_id == Ranking.round_id) & (CalcResult.enrollment_id == Ranking.enrollment_id))
         .join(Enrollment, Enrollment.id == Ranking.enrollment_id)
         .join(Participant, Participant.id == Enrollment.participant_id)
         .join(College, College.id == Enrollment.college_id)
         .where(Ranking.round_id == r.id).order_by(Ranking.category_id, Ranking.rank_no, Enrollment.registration_no))
    by_cat: dict[int, list] = {}
    unit = better = None
    for rk, cr, reg, name, college in db.execute(q):
        unit, better = cr.result_unit, cr.result_better
        lst = by_cat.setdefault(rk.category_id, [])
        if len(lst) < limit:
            lst.append({"rank": rk.rank_no, "tie": rk.tie_group is not None, "tie_group": rk.tie_group,
                        "enrollment_id": rk.enrollment_id, "registration_no": reg, "name": name, "college": college,
                        "final_value": dec_out(cr.final_value), "unit": cr.result_unit, "outcome": cr.outcome,
                        "cut_status": rk.provisional})
    is_stale = stale(r)
    return {
        "edition_id": ed.id,
        "round": {"id": r.id, "code": r.code, "name": r.name, "status": r.status, "seq": r.seq},
        "calc_generation": r.calc_generation, "stale": is_stale,
        "provisional": r.status not in ("APPROVED", "LOCKED") or is_stale,
        "unit": unit, "better": better, "refresh_seconds": refresh,
        "categories": [{"category_id": c.id, "code": c.code, "name": c.name, "rows": by_cat.get(c.id, [])} for c in cats],
        "generated_at": utcnow(),
    }


__all__ = ["router", "AppError"]
