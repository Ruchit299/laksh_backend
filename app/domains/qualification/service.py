"""Qualification workflow: cut-off config, coach resolutions, per-category approval, lock, promotion, reopen,
overrides (blueprint Rev 2 F12, F13, W5, W6).

Coach resolutions (ties at the cut, INCOMPLETE / DISQUALIFIED participants held for the coach) are stored as
insert-only round_approvals rows with action SUBMITTED and snapshot {"resolutions": {...}}. They are valid only
for the calculation generation + rule version they were made against (see scoring.service.pending_resolutions).
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError, not_found
from app.domains.scoring import service as sv
from app.models import (
    CalcResult, CalcTaskResult, Category, Enrollment, PenaltyEvent, QualificationDecision, Ranking, Round,
    RoundApproval, RoundCategoryConfig, RoundParticipant,
)
from app.models.base import utcnow
from app.services.audit import audit
from app.services.common import bump_data, dec_out, edition_writable, invalidate_approvals, lock_round, touch

DECISIONS = ("QUALIFIED", "ELIMINATED", "HELD")


def get_category(db: Session, r: Round, category_id: int) -> Category:
    c = db.get(Category, category_id)
    if c is None or c.edition_id != r.edition_id:
        raise not_found("Category")
    return c


def get_config(db: Session, r: Round, category_id: int) -> RoundCategoryConfig | None:
    return db.scalar(select(RoundCategoryConfig).where(RoundCategoryConfig.round_id == r.id,
                                                       RoundCategoryConfig.category_id == category_id))


def _reason(reason: str | None, what: str = "this action") -> str:
    if not reason or len(reason.strip()) < 3:
        raise AppError("VALIDATION_FAILED", f"A reason is required for {what}")
    return reason.strip()


# ------------------------------------------------------------------------------- cut-off config
def set_config(db: Session, p: Principal, round_id: int, category_id: int, qualify_count: int,
               policy: str, row_version: int | None) -> dict:
    r = lock_round(db, round_id)
    cat = get_category(db, r, category_id)
    p.check("qualification.decide", edition_id=r.edition_id, round_id=r.id, category_id=cat.id)
    edition_writable(db, r.edition_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")
    if qualify_count < 0:
        raise AppError("VALUE_OUT_OF_RANGE", "Qualify count must be 0 or more")
    cfg = get_config(db, r, cat.id)
    if cfg is None:
        cfg = RoundCategoryConfig(round_id=r.id, category_id=cat.id, created_by=p.user_id)
        db.add(cfg)
        before = None
    else:
        if row_version is not None and cfg.row_version != row_version:
            raise AppError("VERSION_CONFLICT", "Cut-off settings were changed by someone else; reload",
                           {"current_row_version": cfg.row_version})
        before = {"qualify_count": cfg.qualify_count, "cutoff_tie_policy": cfg.cutoff_tie_policy}
        touch(cfg, p.user_id)
    cfg.qualify_count, cfg.cutoff_tie_policy = qualify_count, policy
    bump_data(db, r, p.user_id, f"cut-off changed for {cat.code}")  # provisional IN/OUT must be recomputed
    db.flush()
    audit(db, p.user_id, "SET_CUTOFF", "round_category_config", cfg.id, before=before,
          after={"qualify_count": qualify_count, "cutoff_tie_policy": policy, "category": cat.code},
          edition_id=r.edition_id)
    ranked = db.scalar(select(func.count()).select_from(CalcResult).where(
        CalcResult.round_id == r.id, CalcResult.category_id == cat.id, CalcResult.outcome == "RANKED")) or 0
    db.commit()
    warnings = []
    if qualify_count > ranked:
        warnings.append({"code": "N_EXCEEDS_RANKED", "message": f"{qualify_count} exceeds the {ranked} ranked "
                                                                "participants (last calculation)"})
    return {"category_id": cat.id, "qualify_count": qualify_count, "cutoff_tie_policy": policy,
            "row_version": cfg.row_version, "warnings": warnings}


# ------------------------------------------------------------------------------ decisions
def category_decisions(db: Session, r: Round, cat: Category) -> tuple[list[dict], list[dict]]:
    """Final decisions for one category from the last calculation + coach resolutions, and blockers."""
    blockers: list[dict] = []
    cfg = get_config(db, r, cat.id)
    if cfg is None or cfg.qualify_count is None or cfg.cutoff_tie_policy is None:
        blockers.append({"code": "CONFIG_INCOMPLETE", "message": f"{cat.name}: set the qualify count and tie policy"})
    if sv.is_stale(r):
        blockers.append({"code": "CALC_STALE", "message": "Results changed since the last calculation; recalculate"})
    proposed = db.scalar(select(func.count()).select_from(PenaltyEvent)
                         .join(Enrollment, Enrollment.id == PenaltyEvent.enrollment_id)
                         .where(PenaltyEvent.round_id == r.id, PenaltyEvent.current_status == "PROPOSED",
                                Enrollment.category_id == cat.id)) or 0
    if proposed:
        blockers.append({"code": "PENALTIES_PENDING", "message": f"{proposed} proposed penalties await review"})
    res = sv.pending_resolutions(db, r, cat.id)
    ranks = {k.enrollment_id: k for k in db.scalars(select(Ranking).where(Ranking.round_id == r.id,
                                                                          Ranking.category_id == cat.id))}
    rows = db.scalars(select(CalcResult).where(CalcResult.round_id == r.id, CalcResult.category_id == cat.id)).all()
    policy = cfg.cutoff_tie_policy if cfg else None
    decisions: list[dict] = []
    unresolved_ties, unresolved_held = 0, 0
    for c in rows:
        if c.outcome == "NOT_ELIGIBLE":
            continue
        rk = ranks.get(c.enrollment_id)
        resolution = res.get(c.enrollment_id)
        d = {"enrollment_id": c.enrollment_id, "outcome": c.outcome, "rank": rk.rank_no if rk else None,
             "final": dec_out(c.final_value), "version_ids": (c.flags or {}).get("version_ids", []),
             "penalty_revision_ids": (c.flags or {}).get("penalty_revision_ids", [])}
        if c.outcome == "RANKED" and rk is not None:
            if rk.provisional == "IN":
                d.update(decision="QUALIFIED", basis="CUTOFF")
            elif rk.provisional == "OUT":
                d.update(decision="ELIMINATED", basis="CUTOFF")
            elif policy == "INCLUDE_ALL":
                d.update(decision="QUALIFIED", basis="TIE_RESOLUTION", reason="tie policy INCLUDE_ALL")
            elif resolution and resolution["decision"] in ("QUALIFIED", "ELIMINATED"):
                d.update(decision=resolution["decision"], basis="TIE_RESOLUTION", reason=resolution.get("reason"))
            else:
                unresolved_ties += 1
                continue
        else:
            if resolution and resolution["decision"] in ("QUALIFIED", "ELIMINATED"):
                basis = "DISQUALIFIED" if c.outcome == "DISQUALIFIED" else "OVERRIDE"
                d.update(decision=resolution["decision"], basis=basis, reason=resolution.get("reason"))
            else:
                unresolved_held += 1
                continue
        decisions.append(d)
    if unresolved_ties:
        blockers.append({"code": "TIE_AT_CUTOFF", "message": f"{unresolved_ties} tied participants at the cut-off "
                                                             "need a coach decision"})
    if unresolved_held:
        blockers.append({"code": "HELD_UNRESOLVED", "message": f"{unresolved_held} incomplete/disqualified "
                                                               "participants are held for a coach decision"})
    if policy == "STRICT_N" and not unresolved_ties and cfg and cfg.qualify_count is not None:
        ranked_n = sum(1 for c in rows if c.outcome == "RANKED")
        q = sum(1 for d in decisions if d["decision"] == "QUALIFIED" and d["outcome"] == "RANKED")
        if q != min(cfg.qualify_count, ranked_n):
            blockers.append({"code": "TIE_AT_CUTOFF", "message": f"Tie policy STRICT_N needs exactly "
                                                                 f"{min(cfg.qualify_count, ranked_n)} qualifiers; "
                                                                 f"resolutions give {q}"})
    return decisions, blockers


def resolve(db: Session, p: Principal, round_id: int, category_id: int, items: list[dict]) -> dict:
    r = lock_round(db, round_id)
    cat = get_category(db, r, category_id)
    p.check("qualification.decide", edition_id=r.edition_id, round_id=r.id, category_id=cat.id)
    if r.status not in ("ENTRY_CLOSED", "UNDER_REVIEW"):
        raise AppError("INVALID_STATE", f"Round is {r.status}; decisions are made during review")
    if sv.is_stale(r):
        raise AppError("CALC_STALE", "Recalculate before deciding ties")
    if cat.id in sv.approval_state(db, r):
        raise AppError("INVALID_STATE", "This category is already approved; reject the approval first")
    calc = {c.enrollment_id: c for c in db.scalars(select(CalcResult).where(CalcResult.round_id == r.id,
                                                                            CalcResult.category_id == cat.id))}
    ranks = {k.enrollment_id: k for k in db.scalars(select(Ranking).where(Ranking.round_id == r.id,
                                                                          Ranking.category_id == cat.id))}
    current = {str(k): v for k, v in sv.pending_resolutions(db, r, cat.id).items()}
    for it in items:
        eid = it["enrollment_id"]
        c = calc.get(eid)
        if c is None:
            raise AppError("VALIDATION_FAILED", f"Participant {eid} is not in this category's results")
        decision = it["decision"]
        if decision not in DECISIONS:
            raise AppError("VALIDATION_FAILED", "Decision must be QUALIFIED, ELIMINATED or HELD")
        if c.outcome == "RANKED":
            rk = ranks.get(eid)
            if rk is None or rk.provisional != "TIE_AT_CUT":
                raise AppError("BUSINESS_RULE", "Only participants tied at the cut-off can be resolved; use an "
                                                "override for anyone else")
            if decision == "HELD":
                raise AppError("VALIDATION_FAILED", "A tie must be resolved as QUALIFIED or ELIMINATED")
        elif c.outcome == "NOT_ELIGIBLE":
            raise AppError("BUSINESS_RULE", "Participant is not eligible in this round")
        current[str(eid)] = {"decision": decision, "reason": _reason(it.get("reason"), "a coach decision"),
                             "outcome": c.outcome, "by": p.user_id, "at": utcnow().isoformat()}
    row = RoundApproval(round_id=r.id, category_id=cat.id, action="SUBMITTED", actor_id=p.user_id,
                        rule_version=r.rule_version, calc_generation=r.calc_generation,
                        snapshot={"resolutions": current})
    db.add(row)
    db.flush()
    audit(db, p.user_id, "RESOLVE", "round_category", f"{r.id}:{cat.id}", after={"decisions": items},
          edition_id=r.edition_id)
    db.commit()
    decisions, blockers = category_decisions(db, r, cat)
    return {"resolutions": current, "blockers": blockers}


def approve(db: Session, p: Principal, round_id: int, category_id: int, reason: str | None) -> dict:
    r = lock_round(db, round_id)
    cat = get_category(db, r, category_id)
    p.check("qualification.decide", edition_id=r.edition_id, round_id=r.id, category_id=cat.id)
    if r.status != "UNDER_REVIEW":
        raise AppError("INVALID_STATE", f"Round is {r.status}; approval happens UNDER_REVIEW")
    if cat.id in sv.approval_state(db, r):
        raise AppError("INVALID_STATE", "Category is already approved")
    decisions, blockers = category_decisions(db, r, cat)
    if blockers:
        code = blockers[0]["code"]
        code = code if code in ("CALC_STALE", "TIE_AT_CUTOFF", "CONFIG_INCOMPLETE") else "BUSINESS_RULE"
        raise AppError(code, blockers[0]["message"], blockers)
    # snapshot: exact versions / penalty revisions used, so the approved list is reproducible
    ctr = db.execute(select(CalcTaskResult.enrollment_id, CalcTaskResult.task_id, CalcTaskResult.chosen_version_id)
                     .where(CalcTaskResult.round_id == r.id)).all()
    by_enr: dict[int, dict] = {}
    for enr, tid, vid in ctr:
        by_enr.setdefault(enr, {})[str(tid)] = vid
    for d in decisions:
        d["task_versions"] = by_enr.get(d["enrollment_id"], {})
    row = RoundApproval(round_id=r.id, category_id=cat.id, action="APPROVED", actor_id=p.user_id, reason=reason,
                        rule_version=r.rule_version, calc_generation=r.calc_generation,
                        snapshot={"decisions": decisions, "rule_version": r.rule_version,
                                  "calc_generation": r.calc_generation})
    db.add(row)
    db.flush()
    cats = db.scalars(select(Category.id).where(Category.edition_id == r.edition_id)).all()
    approved = sv.approval_state(db, r)
    if all(c in approved for c in cats):
        r.status = "APPROVED"
    audit(db, p.user_id, "APPROVE", "round_category", f"{r.id}:{cat.id}", reason=reason, edition_id=r.edition_id,
          after={"approval_id": row.id, "qualified": sum(1 for d in decisions if d["decision"] == "QUALIFIED"),
                 "calc_generation": r.calc_generation})
    db.commit()
    return {"approval_id": row.id, "round_status": r.status,
            "qualified": sum(1 for d in decisions if d["decision"] == "QUALIFIED"),
            "eliminated": sum(1 for d in decisions if d["decision"] == "ELIMINATED")}


def reject(db: Session, p: Principal, round_id: int, category_id: int, reason: str) -> dict:
    r = lock_round(db, round_id)
    cat = get_category(db, r, category_id)
    p.check("qualification.decide", edition_id=r.edition_id, round_id=r.id, category_id=cat.id)
    if r.status not in ("UNDER_REVIEW", "APPROVED"):
        raise AppError("INVALID_STATE", f"Round is {r.status}")
    reason = _reason(reason, "a rejection")
    db.add(RoundApproval(round_id=r.id, category_id=cat.id, action="REJECTED", actor_id=p.user_id, reason=reason,
                         rule_version=r.rule_version, calc_generation=r.calc_generation, snapshot=None))
    if r.status == "APPROVED":
        r.status = "UNDER_REVIEW"
    audit(db, p.user_id, "REJECT", "round_category", f"{r.id}:{cat.id}", reason=reason, edition_id=r.edition_id)
    db.commit()
    return {"round_status": r.status}


# ----------------------------------------------------------------------------- lock / promote
def _current_decision(db: Session, round_id: int, enrollment_id: int) -> QualificationDecision | None:
    return db.scalar(select(QualificationDecision).where(
        QualificationDecision.round_id == round_id, QualificationDecision.enrollment_id == enrollment_id,
        QualificationDecision.superseded_by.is_(None)).order_by(QualificationDecision.id.desc()).limit(1))


def _record_decision(db: Session, r: Round, enrollment_id: int, decision: str, basis: str, reason: str | None,
                     approval_id: int | None, actor_id: int) -> QualificationDecision:
    prev = _current_decision(db, r.id, enrollment_id)
    qd = QualificationDecision(round_id=r.id, enrollment_id=enrollment_id, decision=decision, basis=basis,
                               reason=(reason or None) and reason[:500], approval_id=approval_id, decided_by=actor_id)
    db.add(qd)
    db.flush()
    if prev is not None:
        prev.superseded_by = qd.id
    return qd


def lock(db: Session, p: Principal, round_id: int) -> dict:
    r = lock_round(db, round_id)
    p.check("rounds.lock", edition_id=r.edition_id, round_id=r.id)
    edition_writable(db, r.edition_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is already locked")
    if r.status != "APPROVED":
        raise AppError("INVALID_STATE", "All four categories must be approved before locking")
    cats = db.scalars(select(Category.id).where(Category.edition_id == r.edition_id)).all()
    approved = sv.approval_state(db, r)
    missing = [c for c in cats if c not in approved]
    if missing or sv.is_stale(r):
        raise AppError("CALC_STALE" if sv.is_stale(r) else "INVALID_STATE",
                       "Approvals are not valid for the current data; re-approve", {"categories": missing})
    rps = {rp.enrollment_id: rp for rp in db.scalars(select(RoundParticipant).where(RoundParticipant.round_id == r.id))}
    counts = {"QUALIFIED": 0, "ELIMINATED": 0, "HELD": 0}
    for cat_id in cats:
        a = approved[cat_id]
        for d in (a.snapshot or {}).get("decisions", []):
            _record_decision(db, r, d["enrollment_id"], d["decision"], d["basis"], d.get("reason"), a.id, p.user_id)
            counts[d["decision"]] += 1
            rp = rps.get(d["enrollment_id"])
            if rp is not None and rp.status not in ("WITHDRAWN", "DISQUALIFIED"):
                rp.status = d["decision"]
                touch(rp, p.user_id)
    db.add(RoundApproval(round_id=r.id, category_id=None, action="LOCKED", actor_id=p.user_id,
                         rule_version=r.rule_version, calc_generation=r.calc_generation,
                         snapshot={"counts": counts, "approval_ids": {str(c): approved[c].id for c in cats}}))
    r.status, r.locked_at, r.locked_by = "LOCKED", utcnow(), p.user_id
    touch(r, p.user_id)
    audit(db, p.user_id, "LOCK", "round", r.id, after=counts, edition_id=r.edition_id)
    db.commit()
    return {"round_status": r.status, "counts": counts}


def next_round(db: Session, r: Round) -> Round | None:
    return db.scalar(select(Round).where(Round.edition_id == r.edition_id, Round.seq == r.seq + 1))


def promote(db: Session, p: Principal, round_id: int) -> dict:
    r = lock_round(db, round_id)
    p.check("rounds.lock", edition_id=r.edition_id, round_id=r.id)
    if r.status != "LOCKED":
        raise AppError("INVALID_STATE", "Only a locked round can promote its qualifiers")
    nxt = next_round(db, r)
    if nxt is None:
        raise AppError("BUSINESS_RULE", "There is no next round (sequence + 1) to promote into")
    nxt = lock_round(db, nxt.id)
    if nxt.status not in ("DRAFT", "OPEN"):
        raise AppError("INVALID_STATE", f"Next round {nxt.code} is {nxt.status}; it must be DRAFT or OPEN")
    qualified = db.scalars(select(RoundParticipant.enrollment_id).where(
        RoundParticipant.round_id == r.id, RoundParticipant.status == "QUALIFIED")).all()
    existing = set(db.scalars(select(RoundParticipant.enrollment_id).where(RoundParticipant.round_id == nxt.id)))
    added = 0
    for eid in qualified:
        if eid in existing:
            continue
        db.add(RoundParticipant(round_id=nxt.id, enrollment_id=eid, status="ELIGIBLE", source="PROMOTION",
                                source_round_id=r.id, created_by=p.user_id))
        added += 1
    if added:
        bump_data(db, nxt, p.user_id, f"promotion from {r.code}")
    audit(db, p.user_id, "PROMOTE", "round", r.id, after={"to_round": nxt.id, "added": added,
                                                           "already_present": len(qualified) - added},
          edition_id=r.edition_id)
    db.commit()
    return {"to_round_id": nxt.id, "added": added, "already_present": len(qualified) - added}


def reopen(db: Session, p: Principal, round_id: int, reason: str) -> dict:
    r = lock_round(db, round_id)
    p.check("rounds.reopen", edition_id=r.edition_id, round_id=r.id)
    edition_writable(db, r.edition_id)
    reason = _reason(reason, "reopening a round")
    if r.status not in ("LOCKED", "APPROVED"):
        raise AppError("INVALID_STATE", f"Round is {r.status}; only APPROVED or LOCKED rounds are reopened")
    db.add(RoundApproval(round_id=r.id, category_id=None, action="REOPENED", actor_id=p.user_id, reason=reason,
                         rule_version=r.rule_version, calc_generation=r.calc_generation, snapshot=None))
    invalidate_approvals(db, r, p.user_id, f"reopened: {reason}")
    r.status, r.locked_at, r.locked_by = "UNDER_REVIEW", None, None
    touch(r, p.user_id)
    downstream = []
    nxt = next_round(db, r)
    if nxt is not None:
        for rp, reg in db.execute(select(RoundParticipant, Enrollment.registration_no)
                                  .join(Enrollment, Enrollment.id == RoundParticipant.enrollment_id)
                                  .where(RoundParticipant.round_id == nxt.id,
                                         RoundParticipant.source_round_id == r.id)).all():
            downstream.append({"round_participant_id": rp.id, "round_id": nxt.id, "enrollment_id": rp.enrollment_id,
                               "registration_no": reg, "status": rp.status})
    audit(db, p.user_id, "REOPEN", "round", r.id, reason=reason, after={"downstream_flagged": len(downstream)},
          edition_id=r.edition_id)
    db.commit()
    return {"round_status": r.status, "downstream": downstream}


def override(db: Session, p: Principal, rp_id: int, status: str, reason: str) -> dict:
    rp = db.get(RoundParticipant, rp_id)
    if rp is None:
        raise not_found("Round participant")
    r = lock_round(db, rp.round_id)
    p.check("rounds.reopen", edition_id=r.edition_id, round_id=r.id)
    edition_writable(db, r.edition_id)
    reason = _reason(reason, "an override")
    e = db.get(Enrollment, rp.enrollment_id)
    if status in ("QUALIFIED", "ELIGIBLE") and e.status in ("WITHDRAWN", "DISQUALIFIED"):
        raise AppError("BUSINESS_RULE", f"Participant is {e.status}; reinstate the enrollment first")
    before = {"status": rp.status, "source": rp.source}
    if status in ("QUALIFIED", "ELIMINATED"):
        _record_decision(db, r, rp.enrollment_id, status, "OVERRIDE", reason, None, p.user_id)
    else:
        rp.source = "OVERRIDE"
    rp.status = status
    touch(rp, p.user_id)
    if r.status != "LOCKED":
        bump_data(db, r, p.user_id, f"override: {reason}")
    audit(db, p.user_id, "OVERRIDE", "round_participant", rp.id, before=before,
          after={"status": status, "source": rp.source}, reason=reason, edition_id=r.edition_id)
    db.commit()
    return {"id": rp.id, "round_id": rp.round_id, "enrollment_id": rp.enrollment_id, "status": rp.status,
            "source": rp.source}


def admit(db: Session, p: Principal, round_id: int, enrollment_id: int, reason: str) -> dict:
    """Super Admin override: put a participant on a round roster they did not qualify for (A5)."""
    r = lock_round(db, round_id)
    p.check("rounds.reopen", edition_id=r.edition_id, round_id=r.id)
    reason = _reason(reason, "an override")
    e = db.get(Enrollment, enrollment_id)
    if e is None or e.edition_id != r.edition_id:
        raise not_found("Enrollment")
    if e.status in ("WITHDRAWN", "DISQUALIFIED"):
        raise AppError("BUSINESS_RULE", f"Participant is {e.status}")
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")
    rp = db.scalar(select(RoundParticipant).where(RoundParticipant.round_id == r.id,
                                                  RoundParticipant.enrollment_id == enrollment_id))
    if rp is not None and rp.status == "ELIGIBLE":
        raise AppError("DUPLICATE", "Participant is already eligible in this round")
    if rp is None:
        rp = RoundParticipant(round_id=r.id, enrollment_id=enrollment_id, status="ELIGIBLE", source="OVERRIDE",
                              created_by=p.user_id)
        db.add(rp)
    else:
        rp.status, rp.source = "ELIGIBLE", "OVERRIDE"
        touch(rp, p.user_id)
    bump_data(db, r, p.user_id, f"override admit: {reason}")
    db.flush()
    audit(db, p.user_id, "OVERRIDE_ADMIT", "round_participant", rp.id, reason=reason,
          after={"round_id": r.id, "enrollment_id": enrollment_id}, edition_id=r.edition_id)
    db.commit()
    return {"id": rp.id, "round_id": r.id, "enrollment_id": enrollment_id, "status": rp.status, "source": rp.source}


def approvals_history(db: Session, r: Round) -> list[dict]:
    from app.models import User

    rows = db.execute(select(RoundApproval, User.full_name).outerjoin(User, User.id == RoundApproval.actor_id)
                      .where(RoundApproval.round_id == r.id).order_by(RoundApproval.id.desc())).all()
    valid = {a.id for a in sv.approval_state(db, r).values()}
    return [{"id": a.id, "category_id": a.category_id, "action": a.action, "actor_id": a.actor_id, "actor_name": n,
             "reason": a.reason, "rule_version": a.rule_version, "calc_generation": a.calc_generation,
             "created_at": a.created_at, "currently_valid": a.id in valid,
             "summary": _summary(a)} for a, n in rows]


def _summary(a: RoundApproval) -> dict | None:
    s = a.snapshot or {}
    if a.action == "APPROVED":
        ds = s.get("decisions", [])
        return {"qualified": sum(1 for d in ds if d["decision"] == "QUALIFIED"),
                "eliminated": sum(1 for d in ds if d["decision"] == "ELIMINATED")}
    if a.action == "SUBMITTED":
        return {"resolutions": len(s.get("resolutions") or {})}
    if a.action == "LOCKED":
        return s.get("counts")
    return None


def decisions_list(db: Session, r: Round) -> list[dict]:
    rows = db.execute(select(QualificationDecision, Enrollment.registration_no)
                      .join(Enrollment, Enrollment.id == QualificationDecision.enrollment_id)
                      .where(QualificationDecision.round_id == r.id).order_by(QualificationDecision.id)).all()
    return [{"id": q.id, "enrollment_id": q.enrollment_id, "registration_no": reg, "decision": q.decision,
             "basis": q.basis, "reason": q.reason, "approval_id": q.approval_id, "decided_by": q.decided_by,
             "decided_at": q.decided_at, "superseded_by": q.superseded_by} for q, reg in rows]
