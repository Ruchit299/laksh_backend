"""Participants + enrollments (blueprint F4, F14, W7).

Handle convention: every `/participants/{id}` path uses the ENROLLMENT id (one person per edition), because
results, sessions and rankings all reference enrollments. The person row (participants.id) is returned as
`participant_id`.
"""
from __future__ import annotations

import re
import secrets

from sqlalchemy import and_, exists, false, func, or_, select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError, not_found
from app.domains.participants.schemas import ParticipantIn, ParticipantPatch
from app.models import (
    CalcResult, Category, College, Edition, Enrollment, Participant, PenaltyEvent, PenaltyEventRevision, PenaltyType,
    QualificationDecision, Ranking, Remark, RemarkRevision, ResultCell, Round, RoundParticipant, SessionEntry, Task,
    TaskResultVersion, TestSession, University, Venue,
)
from app.services.audit import audit, snapshot
from app.services.common import (
    bump_data, check_row_version, clean_name, dec_out, edition_writable, get_or_404, norm, touch,
)
from app.services.seed import category_for

CONTACT_FIELDS = ("phone", "email")


# ------------------------------------------------------------------------------- helpers
def new_qr_token(db: Session) -> str:
    while True:
        t = secrets.token_urlsafe(16)[:22]
        if not db.scalar(select(Enrollment.id).where(Enrollment.qr_token == t)):
            return t


def next_registration_no(db: Session, edition: Edition) -> str:
    prefix = f"{edition.reg_prefix}-"
    regs = db.scalars(select(Enrollment.registration_no).where(
        Enrollment.edition_id == edition.id, Enrollment.registration_no.like(f"{prefix}%"))).all()
    n = 0
    for r in regs:
        m = re.fullmatch(re.escape(prefix) + r"(\d+)", r)
        if m:
            n = max(n, int(m.group(1)))
    return f"{prefix}{n + 1:04d}"


def scope_condition(p: Principal, perm: str, edition_id: int | None):
    """None = unrestricted; otherwise a SQL condition limiting enrollments to the user's scopes."""
    rows = p.scoped_rows(perm, edition_id)
    if rows is None:
        return None
    conds = []
    for s in rows:
        c = [Enrollment.edition_id == s.edition_id]
        if s.session_id:
            c.append(Enrollment.id.in_(select(SessionEntry.enrollment_id).where(SessionEntry.session_id == s.session_id)))
        elif s.round_id:
            c.append(Enrollment.id.in_(select(RoundParticipant.enrollment_id).where(RoundParticipant.round_id == s.round_id)))
        if s.category_id:
            c.append(Enrollment.category_id == s.category_id)
        conds.append(and_(*c))
    return or_(*conds) if conds else false()


def enrollment_out(db: Session, e: Enrollment, part: Participant | None = None, college: College | None = None,
                   category: Category | None = None, contact: bool = False) -> dict:
    part = part or db.get(Participant, e.participant_id)
    college = college or db.get(College, e.college_id)
    category = category or db.get(Category, e.category_id)
    uni = db.get(University, college.university_id) if college else None
    out = {
        "id": e.id, "enrollment_id": e.id, "participant_id": part.id, "edition_id": e.edition_id,
        "full_name": part.full_name, "gender": part.gender, "dob": part.dob,
        "college_id": e.college_id, "college_name": college.name if college else None,
        "university_name": uni.name if uni else None, "is_ksv": bool(uni and uni.is_ksv),
        "category_id": e.category_id, "category_code": category.code if category else None,
        "category_name": category.name if category else None, "registration_no": e.registration_no,
        "qr_token": e.qr_token, "status": e.status, "status_reason": e.status_reason,
        "row_version": e.row_version, "participant_row_version": part.row_version, "created_at": e.created_at,
    }
    if contact:
        out["phone"], out["email"] = part.phone, part.email
    return out


def load_enrollment(db: Session, enrollment_id: int) -> Enrollment:
    e = db.get(Enrollment, enrollment_id)
    if e is None:
        raise not_found("Participant")
    return e


def check_read(db: Session, p: Principal, e: Enrollment) -> None:
    cond = scope_condition(p, "participants.read", e.edition_id)
    if cond is None:
        return
    if not db.scalar(select(exists().where(Enrollment.id == e.id, cond))):
        raise AppError("OUT_OF_SCOPE", "Participant is outside your assigned scope")


def find_duplicates(db: Session, edition_id: int, name_norm: str, college_id: int, gender: str,
                    registration_no: str | None, exclude_id: int | None = None) -> list[int]:
    stmt = (select(Enrollment.id).join(Participant, Participant.id == Enrollment.participant_id)
            .where(Enrollment.edition_id == edition_id,
                   and_(Participant.name_norm == name_norm, Enrollment.college_id == college_id,
                        Participant.gender == gender)))
    ids = set(db.scalars(stmt).all())
    if exclude_id:
        ids.discard(exclude_id)
    return sorted(ids)


def first_open_round(db: Session, edition_id: int) -> Round | None:
    r = db.scalar(select(Round).where(Round.edition_id == edition_id).order_by(Round.seq).limit(1))
    return r if r and r.status in ("DRAFT", "OPEN") else None


# ------------------------------------------------------------------------------ commands
def create_participant(db: Session, p: Principal, body: ParticipantIn) -> dict:
    ed = edition_writable(db, body.edition_id)
    college = get_or_404(db, College, body.college_id, "College")
    uni = db.get(University, college.university_id)
    cat = category_for(db, ed.id, body.gender, uni.is_ksv)
    if cat is None:
        raise AppError("CONFIG_INCOMPLETE", "Edition has no category for this gender/affiliation")
    name = clean_name(body.full_name)
    nn = norm(name)
    reg = clean_name(body.registration_no).upper() if body.registration_no else None
    if reg and db.scalar(select(Enrollment.id).where(Enrollment.edition_id == ed.id, Enrollment.registration_no == reg)):
        raise AppError("DUPLICATE_PARTICIPANT", f"Registration number {reg} is already used")
    dups = find_duplicates(db, ed.id, nn, college.id, body.gender, reg)
    if dups and not body.confirm_duplicate:
        raise AppError("DUPLICATE_PARTICIPANT", "A participant with the same name, college and gender exists",
                       {"existing_enrollment_ids": dups})
    part = Participant(full_name=name, name_norm=nn, gender=body.gender, dob=body.dob,
                       phone=(body.phone or "").strip() or None, email=(body.email or "").strip() or None,
                       created_by=p.user_id)
    db.add(part)
    db.flush()
    e = Enrollment(edition_id=ed.id, participant_id=part.id, college_id=college.id, category_id=cat.id,
                   registration_no=reg or next_registration_no(db, ed), qr_token=new_qr_token(db),
                   status="REGISTERED", created_by=p.user_id)
    db.add(e)
    db.flush()
    r = first_open_round(db, ed.id)
    if r:
        db.add(RoundParticipant(round_id=r.id, enrollment_id=e.id, status="ELIGIBLE", source="SEED",
                                created_by=p.user_id))
        bump_data(db, r, p.user_id, "participant added")
    audit(db, p.user_id, "CREATE", "participant", e.id,
          after={**snapshot(part, ["full_name", "gender", "dob"]), **snapshot(e, ["registration_no", "college_id",
                                                                                   "category_id"])},
          edition_id=ed.id)
    db.commit()
    return enrollment_out(db, e, part, college, cat, contact=p.allowed("participants.contact", edition_id=ed.id))


def update_participant(db: Session, p: Principal, e: Enrollment, body: ParticipantPatch) -> dict:
    edition_writable(db, e.edition_id)
    part = db.get(Participant, e.participant_id)
    check_row_version(e, body.row_version)
    before = {**snapshot(part), **snapshot(e)}
    data = body.model_dump(exclude_unset=True, exclude={"row_version"})
    if "full_name" in data and data["full_name"]:
        part.full_name = clean_name(data["full_name"])
        part.name_norm = norm(part.full_name)
    for f in ("dob", "phone", "email"):
        if f in data:
            v = data[f]
            setattr(part, f, (v.strip() or None) if isinstance(v, str) else v)
    gender = data.get("gender") or part.gender
    college_id = data.get("college_id") or e.college_id
    if gender != part.gender or college_id != e.college_id:
        college = get_or_404(db, College, college_id, "College")
        uni = db.get(University, college.university_id)
        cat = category_for(db, e.edition_id, gender, uni.is_ksv)
        if cat.id != e.category_id and db.scalar(select(func.count()).select_from(ResultCell).where(
                ResultCell.enrollment_id == e.id)):
            raise AppError("BUSINESS_RULE", "Category cannot change once results exist; use college recategorise")
        part.gender, e.college_id, e.category_id = gender, college.id, cat.id
        for r in db.scalars(select(Round).join(RoundParticipant, RoundParticipant.round_id == Round.id)
                            .where(RoundParticipant.enrollment_id == e.id, Round.status != "LOCKED")):
            bump_data(db, r, p.user_id, "participant category changed")
    dups = find_duplicates(db, e.edition_id, part.name_norm, e.college_id, part.gender, None, exclude_id=e.id)
    if dups and ("full_name" in data or "college_id" in data or "gender" in data):
        raise AppError("DUPLICATE_PARTICIPANT", "Another participant has the same name, college and gender",
                       {"existing_enrollment_ids": dups})
    touch(part, p.user_id)
    touch(e, p.user_id)
    after = {**snapshot(part), **snapshot(e)}
    audit(db, p.user_id, "UPDATE", "participant", e.id, before=before, after=after, edition_id=e.edition_id)
    db.commit()
    return enrollment_out(db, e, part, contact=p.allowed("participants.contact", edition_id=e.edition_id))


STATUS_ACTIONS = {
    "withdraw": ("WITHDRAWN", "WITHDRAWN"),
    "disqualify": ("DISQUALIFIED", "DISQUALIFIED"),
    "reinstate": ("ACTIVE", "ELIGIBLE"),
}


def change_status(db: Session, p: Principal, e: Enrollment, action: str, reason: str) -> dict:
    """W7: enrollment status + round_participants of non-locked rounds; approvals invalidated via bump_data."""
    edition_writable(db, e.edition_id)
    target, rp_target = STATUS_ACTIONS[action]
    if action == "reinstate" and e.status not in ("WITHDRAWN", "DISQUALIFIED"):
        raise AppError("INVALID_STATE", "Only withdrawn or disqualified participants can be reinstated")
    if action != "reinstate" and e.status == target:
        raise AppError("INVALID_STATE", f"Participant is already {target}")
    before = e.status
    e.status, e.status_reason = target, reason.strip()
    touch(e, p.user_id)
    affected, skipped = [], []
    rows = db.execute(select(RoundParticipant, Round).join(Round, Round.id == RoundParticipant.round_id)
                      .where(RoundParticipant.enrollment_id == e.id).order_by(Round.seq)).all()
    for rp, r in rows:
        if r.status == "LOCKED":
            skipped.append(r.id)
            continue
        if action == "reinstate":
            if rp.status not in ("WITHDRAWN", "DISQUALIFIED"):
                continue
        elif rp.status in ("ELIMINATED",):
            continue
        db.execute(select(Round).where(Round.id == r.id).with_for_update())
        rp.status = rp_target
        touch(rp, p.user_id)
        bump_data(db, r, p.user_id, f"participant {action}")
        affected.append(r.id)
    audit(db, p.user_id, action.upper(), "enrollment", e.id, before={"status": before},
          after={"status": target, "rounds": affected, "locked_rounds_unchanged": skipped},
          reason=reason.strip(), edition_id=e.edition_id)
    db.commit()
    out = enrollment_out(db, e, contact=p.allowed("participants.contact", edition_id=e.edition_id))
    out["affected_rounds"], out["locked_rounds_unchanged"] = affected, skipped
    return out


# ------------------------------------------------------------------------------- history
def history(db: Session, p: Principal, e: Enrollment) -> dict:
    detail = p.allowed("results.read", edition_id=e.edition_id)
    rounds_out = []
    rps = db.execute(select(RoundParticipant, Round).join(Round, Round.id == RoundParticipant.round_id)
                     .where(RoundParticipant.enrollment_id == e.id).order_by(Round.seq)).all()
    for rp, r in rps:
        item = {"round_id": r.id, "round_code": r.code, "round_name": r.name, "round_seq": r.seq,
                "round_status": r.status, "participant_status": rp.status, "source": rp.source}
        sess = db.execute(select(TestSession, Venue, SessionEntry.sr_no)
                          .join(SessionEntry, SessionEntry.session_id == TestSession.id)
                          .join(Venue, Venue.id == TestSession.venue_id)
                          .where(TestSession.round_id == r.id, SessionEntry.enrollment_id == e.id)).first()
        item["session"] = ({"id": sess[0].id, "venue": sess[1].name, "date": sess[0].session_date,
                            "slot": sess[0].slot_label, "sr_no": sess[2]} if sess else None)
        calc = db.scalar(select(CalcResult).where(CalcResult.round_id == r.id, CalcResult.enrollment_id == e.id))
        rank = db.scalar(select(Ranking).where(Ranking.round_id == r.id, Ranking.enrollment_id == e.id))
        item["calc"] = ({"outcome": calc.outcome, "result_unit": calc.result_unit, "raw_total": dec_out(calc.raw_total),
                         "time_penalty_seconds": dec_out(calc.time_penalty_seconds),
                         "points_deduction": dec_out(calc.points_deduction),
                         "percent_reduction": dec_out(calc.percent_reduction),
                         "final_value": dec_out(calc.final_value), "calc_generation": calc.calc_generation}
                        if calc else None)
        item["rank"] = ({"rank": rank.rank_no, "tie_group": rank.tie_group, "provisional": rank.provisional}
                        if rank else None)
        decs = db.scalars(select(QualificationDecision).where(QualificationDecision.round_id == r.id,
                                                              QualificationDecision.enrollment_id == e.id)
                          .order_by(QualificationDecision.decided_at)).all()
        item["decisions"] = [{"id": d.id, "decision": d.decision, "basis": d.basis, "reason": d.reason,
                              "decided_at": d.decided_at, "superseded_by": d.superseded_by} for d in decs]
        if detail:
            cells = db.execute(select(ResultCell, Task).join(Task, Task.id == ResultCell.task_id)
                               .where(ResultCell.round_id == r.id, ResultCell.enrollment_id == e.id)
                               .order_by(Task.sort_order, ResultCell.attempt_no)).all()
            item["results"] = []
            for cell, t in cells:
                versions = db.scalars(select(TaskResultVersion).where(TaskResultVersion.cell_id == cell.id)
                                      .order_by(TaskResultVersion.version_no)).all()
                cur = next((v for v in versions if v.id == cell.current_version_id), None)
                item["results"].append({
                    "cell_id": cell.id, "task_id": t.id, "task_code": t.code, "task_name": t.name, "unit": t.unit,
                    "attempt_no": cell.attempt_no, "current_version_no": cell.current_version_no,
                    "current": _version_out(cur) if cur else None,
                    "versions": [_version_out(v) for v in versions],
                })
            item["penalties"] = []
            for ev in db.scalars(select(PenaltyEvent).where(PenaltyEvent.round_id == r.id,
                                                           PenaltyEvent.enrollment_id == e.id).order_by(PenaltyEvent.id)):
                revs = db.execute(select(PenaltyEventRevision, PenaltyType)
                                  .join(PenaltyType, PenaltyType.id == PenaltyEventRevision.penalty_type_id)
                                  .where(PenaltyEventRevision.penalty_event_id == ev.id)
                                  .order_by(PenaltyEventRevision.revision_no)).all()
                item["penalties"].append({
                    "id": ev.id, "task_id": ev.task_id, "current_status": ev.current_status,
                    "current_revision_no": ev.current_revision_no,
                    "revisions": [{"revision_no": rv.revision_no, "action": rv.action, "penalty_type_code": pt.code,
                                   "penalty_type_label": pt.label, "effect": pt.effect, "count": rv.count,
                                   "value_override": dec_out(rv.value_override), "status_after": rv.status_after,
                                   "source": rv.source, "source_text": rv.source_text, "reason": rv.reason,
                                   "actor_id": rv.actor_id, "created_at": rv.created_at} for rv, pt in revs],
                })
            item["remarks"] = []
            for rm in db.scalars(select(Remark).where(Remark.round_id == r.id, Remark.enrollment_id == e.id)
                                 .order_by(Remark.id)):
                revs = db.scalars(select(RemarkRevision).where(RemarkRevision.remark_id == rm.id)
                                  .order_by(RemarkRevision.revision_no)).all()
                item["remarks"].append({
                    "id": rm.id, "task_id": rm.task_id, "current_status": rm.current_status,
                    "revisions": [{"revision_no": v.revision_no, "action": v.action, "kind": v.kind, "body": v.body,
                                   "status_after": v.status_after, "reason": v.reason, "actor_id": v.actor_id,
                                   "created_at": v.created_at} for v in revs],
                })
        rounds_out.append(item)
    return {"participant": enrollment_out(db, e, contact=p.allowed("participants.contact", edition_id=e.edition_id)),
            "detail": detail, "rounds": rounds_out}


def _version_out(v: TaskResultVersion) -> dict:
    return {"id": v.id, "version_no": v.version_no, "value_num": dec_out(v.value_num), "value_grade": v.value_grade,
            "unit": v.unit, "status": v.status, "change_kind": v.change_kind, "reason": v.reason, "source": v.source,
            "import_batch_id": v.import_batch_id, "actor_id": v.actor_id, "created_at": v.created_at}
