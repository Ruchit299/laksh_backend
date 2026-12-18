"""/api test sessions (venue, date, slot) and participant assignment. Sheets (xlsx/pdf) live in reports."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.models import (
    Category, College, Edition, Enrollment, Participant, ResultCell, Round, RoundParticipant, SessionEntry,
    TestSession, Venue,
)
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, get_or_404, lock_round, norm, paginate, touch

router = APIRouter(tags=["sessions"])
MANAGE = require("sessions.manage")
READ = require("sessions.read")
ASSIGNABLE = ("ELIGIBLE", "HELD")


class SessionIn(TrimmedModel):
    venue_id: int
    session_date: date
    slot_label: str = Field(min_length=1, max_length=32)
    starts_at: datetime | None = None


class SessionPatch(TrimmedModel):
    venue_id: int | None = None
    session_date: date | None = None
    slot_label: str | None = Field(default=None, min_length=1, max_length=32)
    starts_at: datetime | None = None
    status: str | None = Field(default=None, pattern="^(PLANNED|IN_PROGRESS|DONE)$")
    row_version: int | None = None


class EntryIn(TrimmedModel):
    enrollment_id: int
    sr_no: int | None = Field(default=None, ge=1, le=100000)


class EntriesIn(TrimmedModel):
    entries: list[EntryIn] = Field(max_length=5000)


def _date_warnings(db: Session, r: Round, d: date) -> list[dict]:
    ed = db.get(Edition, r.edition_id)
    if (ed.starts_on and d < ed.starts_on) or (ed.ends_on and d > ed.ends_on):
        return [{"code": "OUTSIDE_EDITION_DATES", "message": "Session date is outside the edition dates"}]
    return []


def _not_locked(r: Round) -> None:
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")


def _unique_slot(db: Session, round_id: int, venue_id: int, d: date, slot: str, exclude: int | None = None) -> None:
    stmt = select(TestSession.id).where(TestSession.round_id == round_id, TestSession.venue_id == venue_id,
                                        TestSession.session_date == d, TestSession.slot_label == slot)
    if exclude:
        stmt = stmt.where(TestSession.id != exclude)
    if db.scalar(stmt):
        raise AppError("DUPLICATE", "A session with this venue, date and slot already exists in the round")


def _venue(db: Session, venue_id: int) -> Venue:
    v = db.get(Venue, venue_id)
    if v is None or v.deleted_at is not None:
        raise AppError("VALIDATION_FAILED", "Unknown venue")
    return v


def session_out(db: Session, s: TestSession, with_entries: bool = False) -> dict:
    v = db.get(Venue, s.venue_id)
    out = {"id": s.id, "round_id": s.round_id, "venue_id": s.venue_id, "venue_name": v.name if v else None,
           "session_date": s.session_date, "slot_label": s.slot_label, "starts_at": s.starts_at, "status": s.status,
           "row_version": s.row_version,
           "entry_count": db.scalar(select(func.count()).select_from(SessionEntry)
                                    .where(SessionEntry.session_id == s.id)) or 0}
    if with_entries:
        rows = db.execute(
            select(SessionEntry, Enrollment, Participant, College, Category)
            .join(Enrollment, Enrollment.id == SessionEntry.enrollment_id)
            .join(Participant, Participant.id == Enrollment.participant_id)
            .join(College, College.id == Enrollment.college_id)
            .join(Category, Category.id == Enrollment.category_id)
            .where(SessionEntry.session_id == s.id).order_by(SessionEntry.sr_no)
        ).all()
        out["entries"] = [{
            "sr_no": se.sr_no, "enrollment_id": e.id, "registration_no": e.registration_no,
            "participant_id": pa.id, "full_name": pa.full_name, "gender": pa.gender, "college_id": c.id,
            "college_name": c.name, "category_id": cat.id, "category_code": cat.code, "category_name": cat.name,
            "enrollment_status": e.status,
        } for se, e, pa, c, cat in rows]
    return out


def _check_read(p: Principal, db: Session, s: TestSession) -> Round:
    r = db.get(Round, s.round_id)
    p.check("sessions.read", edition_id=r.edition_id, round_id=r.id, session_id=s.id)
    return r


@router.get("/rounds/{round_id}/sessions")
def list_sessions(round_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    r = get_or_404(db, Round, round_id, "Round")
    scopes = p.scoped_rows("sessions.read", r.edition_id)
    stmt = select(TestSession).where(TestSession.round_id == r.id).order_by(TestSession.session_date,
                                                                             TestSession.slot_label, TestSession.id)
    sessions = db.scalars(stmt).all()
    if scopes is not None:
        sessions = [s for s in sessions if p.scope_matches(r.edition_id, r.id, None, s.id)]
    return [session_out(db, s) for s in sessions]


@router.post("/rounds/{round_id}/sessions", status_code=201)
def create_session(round_id: int, body: SessionIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    r = lock_round(db, round_id)
    p.check("sessions.manage", edition_id=r.edition_id)
    _not_locked(r)
    _venue(db, body.venue_id)
    slot = body.slot_label.strip()
    _unique_slot(db, r.id, body.venue_id, body.session_date, slot)
    s = TestSession(round_id=r.id, venue_id=body.venue_id, session_date=body.session_date, slot_label=slot,
                    starts_at=body.starts_at, status="PLANNED", created_by=p.user_id)
    db.add(s)
    db.flush()
    audit(db, p.user_id, "CREATE", "test_session", s.id, after=snapshot(s), edition_id=r.edition_id)
    db.commit()
    return {**session_out(db, s, True), "warnings": _date_warnings(db, r, s.session_date)}


@router.get("/sessions/{session_id}")
def get_session(session_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    s = get_or_404(db, TestSession, session_id, "Session")
    _check_read(p, db, s)
    return session_out(db, s, True)


@router.patch("/sessions/{session_id}")
def patch_session(session_id: int, body: SessionPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    s = get_or_404(db, TestSession, session_id, "Session")
    r = lock_round(db, s.round_id)
    p.check("sessions.manage", edition_id=r.edition_id)
    _not_locked(r)
    check_row_version(s, body.row_version)
    before = snapshot(s)
    venue_id = body.venue_id or s.venue_id
    d = body.session_date or s.session_date
    slot = body.slot_label.strip() if body.slot_label else s.slot_label
    if body.venue_id:
        _venue(db, body.venue_id)
    if (venue_id, d, slot) != (s.venue_id, s.session_date, s.slot_label):
        _unique_slot(db, r.id, venue_id, d, slot, exclude=s.id)
    s.venue_id, s.session_date, s.slot_label = venue_id, d, slot
    if body.starts_at is not None:
        s.starts_at = body.starts_at
    if body.status:
        s.status = body.status
    touch(s, p.user_id)
    audit(db, p.user_id, "UPDATE", "test_session", s.id, before=before, after=snapshot(s), edition_id=r.edition_id)
    db.commit()
    return {**session_out(db, s, True), "warnings": _date_warnings(db, r, s.session_date)}


@router.put("/sessions/{session_id}/entries")
def put_entries(session_id: int, body: EntriesIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    s = get_or_404(db, TestSession, session_id, "Session")
    r = lock_round(db, s.round_id)
    p.check("sessions.manage", edition_id=r.edition_id)
    _not_locked(r)
    ids = [e.enrollment_id for e in body.entries]
    if len(set(ids)) != len(ids):
        raise AppError("VALIDATION_FAILED", "A participant appears twice in the list")
    given = [e.sr_no for e in body.entries if e.sr_no is not None]
    if len(set(given)) != len(given):
        raise AppError("VALIDATION_FAILED", "SR numbers must be unique")

    statuses = dict(db.execute(select(RoundParticipant.enrollment_id, RoundParticipant.status)
                               .where(RoundParticipant.round_id == r.id, RoundParticipant.enrollment_id.in_(ids))).all())
    bad = [i for i in ids if statuses.get(i) not in ASSIGNABLE]
    if bad:
        raise AppError("BUSINESS_RULE", "Only eligible participants of this round can be assigned",
                       {"enrollment_ids": bad})
    elsewhere = db.execute(
        select(SessionEntry.enrollment_id, SessionEntry.session_id).join(TestSession, TestSession.id == SessionEntry.session_id)
        .where(TestSession.round_id == r.id, TestSession.id != s.id, SessionEntry.enrollment_id.in_(ids))
    ).all()
    if elsewhere:
        raise AppError("BUSINESS_RULE", "Some participants are already assigned to another session of this round",
                       {"conflicts": [{"enrollment_id": e, "session_id": sid} for e, sid in elsewhere]})

    current = db.scalars(select(SessionEntry).where(SessionEntry.session_id == s.id)).all()
    removed = [c.enrollment_id for c in current if c.enrollment_id not in set(ids)]
    if removed:
        with_results = sorted(set(db.scalars(select(ResultCell.enrollment_id).where(
            ResultCell.round_id == r.id, ResultCell.enrollment_id.in_(removed)))))
        if with_results:
            raise AppError("BUSINESS_RULE", "Participants with results cannot be removed from their session",
                           {"enrollment_ids": with_results})
    before = sorted((c.sr_no, c.enrollment_id) for c in current)

    used = set(given)
    next_no = 1
    assigned: list[tuple[int, int]] = []
    for e in body.entries:
        no = e.sr_no
        if no is None:
            while next_no in used:
                next_no += 1
            no = next_no
            used.add(no)
        assigned.append((e.enrollment_id, no))
    db.execute(delete(SessionEntry).where(SessionEntry.session_id == s.id))
    db.flush()
    for enr, no in assigned:
        db.add(SessionEntry(session_id=s.id, enrollment_id=enr, sr_no=no, created_by=p.user_id))
    # keep result cells pointing at this session for retained participants
    audit(db, p.user_id, "SET_ENTRIES", "test_session", s.id, before={"entries": before},
          after={"entries": sorted((n, e) for e, n in assigned)}, edition_id=r.edition_id)
    db.commit()
    return {**session_out(db, s, True), "warnings": _date_warnings(db, r, s.session_date)}


@router.get("/rounds/{round_id}/eligible")
def eligible(round_id: int, unassigned: bool = True, q: str | None = None, category_id: int | None = None,
             page: int = 1, page_size: int = Query(100, le=500), p: Principal = Depends(MANAGE),
             db: Session = Depends(get_db)):
    r = get_or_404(db, Round, round_id, "Round")
    p.check("sessions.manage", edition_id=r.edition_id)
    stmt = (select(RoundParticipant, Enrollment, Participant, College, Category)
            .join(Enrollment, Enrollment.id == RoundParticipant.enrollment_id)
            .join(Participant, Participant.id == Enrollment.participant_id)
            .join(College, College.id == Enrollment.college_id)
            .join(Category, Category.id == Enrollment.category_id)
            .where(RoundParticipant.round_id == r.id, RoundParticipant.status.in_(ASSIGNABLE))
            .order_by(Category.sort_order, Participant.name_norm))
    if unassigned:
        assigned = (select(SessionEntry.enrollment_id).join(TestSession, TestSession.id == SessionEntry.session_id)
                    .where(TestSession.round_id == r.id))
        stmt = stmt.where(RoundParticipant.enrollment_id.not_in(assigned))
    if category_id:
        stmt = stmt.where(Enrollment.category_id == category_id)
    if q:
        n = norm(q)
        stmt = stmt.where((Participant.name_norm.like(f"%{n}%")) | (Enrollment.registration_no.like(f"%{q.strip()}%")))

    def m(row):
        rp, e, pa, c, cat = row
        return {"enrollment_id": e.id, "registration_no": e.registration_no, "full_name": pa.full_name,
                "gender": pa.gender, "college_name": c.name, "category_id": cat.id, "category_code": cat.code,
                "round_status": rp.status}

    return paginate(db, stmt, page, page_size, mapper=m)
