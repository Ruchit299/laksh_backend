"""Scoring domain: load typed inputs from TiDB, run the pure engine, persist calc_* and rankings.

Public helpers used by other domains:
  current_profile(db, round_id)             -> ScoringProfile | None
  current_rule_version(db, round_id)        -> int | None
  current_rules(db, round_id)               -> list[PenaltyRule]   (the active rule set)
  find_rule(rules, penalty_type_id, task_id)-> PenaltyRule | None  (task rule over round-total rule)
  ensure_fresh(db, round_id, actor_id)      -> recalculates when stale (reports/exports call this)
  approval_state(db, round)                 -> {category_id: RoundApproval} valid at current generation
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from app.core.errors import AppError, not_found
from app.engine.evaluate import evaluate
from app.engine.explain import evaluation_dict
from app.engine.rank import provisional, rank_category
from app.engine.types import AttemptValue, ParticipantInput, PenaltyInput, ProfileSpec, RuleSpec, TaskSpec
from app.engine.units import NotConfigured
from app.models import (
    AuditLog, CalcResult, CalcTaskResult, Category, College, Enrollment, GradeScale, Participant, PenaltyEvent,
    PenaltyEventRevision, PenaltyRule, PenaltyType, Ranking, ResultCell, Round, RoundApproval, RoundCategoryConfig,
    RoundParticipant, ScoringProfile, Task, TaskResultVersion,
)
from app.models.base import utcnow
from app.services.audit import audit
from app.services.common import dec_out, lock_round

RULE_SET_ENTITY = "penalty_rule_set"
INELIGIBLE_RP = ("WITHDRAWN", "DISQUALIFIED")
INELIGIBLE_ENROLLMENT = ("WITHDRAWN", "DISQUALIFIED")


# ------------------------------------------------------------------------------ configuration
def current_profile(db: Session, round_id: int) -> ScoringProfile | None:
    return db.scalar(select(ScoringProfile).where(ScoringProfile.round_id == round_id)
                     .order_by(ScoringProfile.version.desc()).limit(1))


def profile_spec(row: ScoringProfile) -> ProfileSpec:
    return ProfileSpec(
        result_unit=row.result_unit, result_better=row.result_better, aggregate=row.aggregate,
        ranking_task_ids=tuple(int(x) for x in (row.ranking_task_ids or [])), expression=row.expression,
        conversions={str(k): v for k, v in (row.conversions or {}).items()}, tiebreak=tuple(row.tiebreak or ()),
        incomplete_policy=row.incomplete_policy, fixed_value=row.fixed_value, percent_base=row.percent_base,
        percent_combine=row.percent_combine, points_floor_zero=row.points_floor_zero, rounding=row.rounding,
        version=row.version,
    )


def task_specs(db: Session, round_id: int) -> dict[int, TaskSpec]:
    tasks = db.scalars(select(Task).where(Task.round_id == round_id).order_by(Task.sort_order, Task.id)).all()
    grades: dict[int, list[GradeScale]] = defaultdict(list)
    if tasks:
        for g in db.scalars(select(GradeScale).where(GradeScale.task_id.in_([t.id for t in tasks]))):
            grades[g.task_id].append(g)
    return {
        t.id: TaskSpec(
            id=t.id, code=t.code, name=t.name, measure=t.measure, unit=t.unit, better=t.better,
            attempt_policy=t.attempt_policy, counts_toward_rank=bool(t.counts_toward_rank),
            grades={g.grade: g.ordinal for g in grades[t.id]}, grade_points={g.grade: g.points for g in grades[t.id]},
        )
        for t in tasks
    }


def current_rule_version(db: Session, round_id: int) -> int | None:
    ptr = db.scalar(select(AuditLog).where(AuditLog.entity == RULE_SET_ENTITY, AuditLog.entity_id == str(round_id))
                    .order_by(AuditLog.id.desc()).limit(1))
    if ptr is not None and ptr.after_json:
        return int(ptr.after_json["rule_version"])
    return db.scalar(select(func.max(PenaltyRule.rule_version)).where(PenaltyRule.round_id == round_id))


def current_rules(db: Session, round_id: int) -> list[PenaltyRule]:
    v = current_rule_version(db, round_id)
    if v is None:
        return []
    return list(db.scalars(select(PenaltyRule).where(PenaltyRule.round_id == round_id, PenaltyRule.rule_version == v)
                           .order_by(PenaltyRule.id)))


def find_rule(rules: list[PenaltyRule], penalty_type_id: int, task_id: int | None) -> PenaltyRule | None:
    if task_id is not None:
        for r in rules:
            if r.penalty_type_id == penalty_type_id and r.target == "TASK" and r.task_id == task_id:
                return r
    for r in rules:
        if r.penalty_type_id == penalty_type_id and r.target == "ROUND_TOTAL":
            return r
    return None


def rule_specs(db: Session, rules: list[PenaltyRule]) -> list[RuleSpec]:
    if not rules:
        return []
    types = {t.id: t for t in db.scalars(select(PenaltyType).where(PenaltyType.id.in_({r.penalty_type_id for r in rules})))}
    return [RuleSpec(penalty_type_id=r.penalty_type_id, code=types[r.penalty_type_id].code,
                     effect=types[r.penalty_type_id].effect, value_unit=types[r.penalty_type_id].value_unit,
                     target=r.target, task_id=r.task_id, value=r.value, max_count=r.max_count, dq_scope=r.dq_scope)
            for r in rules]


def get_round(db: Session, round_id: int) -> Round:
    r = db.get(Round, round_id)
    if r is None:
        raise not_found("Round")
    return r


def is_stale(r: Round) -> bool:
    return r.calc_generation != r.data_generation or r.calc_rule_version != r.rule_version


# ------------------------------------------------------------------------------------ inputs
def load_inputs(db: Session, r: Round, only_enrollment: int | None = None) -> list[ParticipantInput]:
    rp_stmt = select(RoundParticipant, Enrollment).join(Enrollment, Enrollment.id == RoundParticipant.enrollment_id) \
        .where(RoundParticipant.round_id == r.id)
    if only_enrollment:
        rp_stmt = rp_stmt.where(RoundParticipant.enrollment_id == only_enrollment)
    people: dict[int, ParticipantInput] = {}
    for rp, e in db.execute(rp_stmt).all():
        people[e.id] = ParticipantInput(
            enrollment_id=e.id, category_id=e.category_id,
            eligible=rp.status not in INELIGIBLE_RP and e.status not in INELIGIBLE_ENROLLMENT,
        )
    cell_stmt = (select(ResultCell.enrollment_id, ResultCell.task_id, ResultCell.attempt_no, TaskResultVersion.id,
                        TaskResultVersion.status, TaskResultVersion.value_num, TaskResultVersion.value_grade,
                        Enrollment.category_id)
                 .join(TaskResultVersion, TaskResultVersion.id == ResultCell.current_version_id)
                 .join(Enrollment, Enrollment.id == ResultCell.enrollment_id)
                 .where(ResultCell.round_id == r.id))
    if only_enrollment:
        cell_stmt = cell_stmt.where(ResultCell.enrollment_id == only_enrollment)
    for enr, tid, att, vid, status, vnum, vgrade, cat in db.execute(cell_stmt).all():
        if status == "CLEARED":
            continue
        p = people.get(enr)
        if p is None:  # results exist but the participant is not on this round's roster
            p = people[enr] = ParticipantInput(enrollment_id=enr, category_id=cat, eligible=False)
        p.attempts.setdefault(tid, []).append(AttemptValue(vid, att, status, vnum, vgrade))
    pen_stmt = (select(PenaltyEvent.id, PenaltyEvent.enrollment_id, PenaltyEvent.task_id, PenaltyEventRevision.id,
                       PenaltyEventRevision.penalty_type_id, PenaltyEventRevision.count,
                       PenaltyEventRevision.value_override)
                .join(PenaltyEventRevision, PenaltyEventRevision.id == PenaltyEvent.current_revision_id)
                .where(PenaltyEvent.round_id == r.id, PenaltyEvent.current_status == "CONFIRMED"))
    if only_enrollment:
        pen_stmt = pen_stmt.where(PenaltyEvent.enrollment_id == only_enrollment)
    for eid, enr, tid, rid, ptype, count, override in db.execute(pen_stmt).all():
        if enr in people:
            people[enr].penalties.append(PenaltyInput(eid, rid, ptype, tid, count, override))
    return [people[k] for k in sorted(people)]


def engine_config(db: Session, r: Round) -> tuple[ProfileSpec, dict[int, TaskSpec], list[RuleSpec]]:
    row = current_profile(db, r.id)
    if row is None:
        raise AppError("CONFIG_INCOMPLETE", "This round has no scoring profile yet",
                       [{"code": "PROFILE_MISSING", "message": "Create a scoring profile"}])
    return profile_spec(row), task_specs(db, r.id), rule_specs(db, current_rules(db, r.id))


def _config_error(e: NotConfigured, enrollment_id: int | None = None) -> AppError:
    return AppError("CONFIG_INCOMPLETE", e.message,
                    [{"code": e.code, "message": e.message, "enrollment_id": enrollment_id, **e.details}])


def evaluate_all(db: Session, r: Round):
    profile, tasks, rules = engine_config(db, r)
    evals = []
    for p in load_inputs(db, r):
        try:
            evals.append(evaluate(p, profile, tasks, rules))
        except NotConfigured as e:
            raise _config_error(e, p.enrollment_id) from None
    return profile, tasks, evals


# ---------------------------------------------------------------------------------- recalc
def recalculate(db: Session, round_id: int, actor_id: int | None, *, commit: bool = True) -> dict:
    # Round row lock first: entry batches also lock the round, so data_generation cannot move during the run.
    r = lock_round(db, round_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked; results are final")
    gen, rule_v = r.data_generation, r.rule_version
    profile, tasks, evals = evaluate_all(db, r)
    cfg = {c.category_id: c for c in db.scalars(select(RoundCategoryConfig).where(RoundCategoryConfig.round_id == r.id))}
    db.execute(delete(Ranking).where(Ranking.round_id == r.id))
    db.execute(delete(CalcResult).where(CalcResult.round_id == r.id))
    db.execute(delete(CalcTaskResult).where(CalcTaskResult.round_id == r.id))
    now = utcnow()
    ctr_rows, cr_rows, rk_rows = [], [], []
    counts: dict[str, int] = defaultdict(int)
    for ev in evals:
        counts[ev.outcome] += 1
        for to in ev.tasks.values():
            if to.raw is None and to.outcome == "OK":
                continue
            ctr_rows.append(dict(
                round_id=r.id, enrollment_id=ev.enrollment_id, task_id=to.task_id,
                chosen_version_id=to.chosen_version_id, raw_value=to.raw.value if to.raw is not None else None,
                raw_unit=to.unit, time_penalty_seconds=to.time_penalty_seconds, points_deduction=to.points_deduction,
                percent_reduction=to.percent_reduction,
                adjusted_value=to.adjusted.value if to.adjusted is not None else None, points_value=to.points_value,
                outcome=to.outcome, calc_generation=gen, rule_version=rule_v))
        flags = dict(ev.flags)
        flags["penalty_revision_ids"] = ev.penalty_revision_ids
        flags["version_ids"] = ev.version_ids
        cr_rows.append(dict(
            round_id=r.id, enrollment_id=ev.enrollment_id, category_id=ev.category_id, result_unit=ev.result_unit,
            result_better=ev.result_better, raw_total=ev.raw_total, time_penalty_seconds=ev.time_penalty_seconds,
            points_deduction=ev.points_deduction, percent_reduction=ev.percent_reduction, final_value=ev.final,
            outcome=ev.outcome, flags=flags, calc_generation=gen, rule_version=rule_v, computed_at=now))
    by_cat: dict[int, list] = defaultdict(list)
    for ev in evals:
        by_cat[ev.category_id].append(ev)
    for cat_id, group in by_cat.items():
        c = cfg.get(cat_id)
        rows = provisional(rank_category(group, profile, tasks), c.qualify_count if c else None)
        for row in rows:
            rk_rows.append(dict(round_id=r.id, category_id=cat_id, enrollment_id=row.enrollment_id,
                                rank_no=row.rank_no, tie_group=row.tie_group, tiebreak_trace=row.trace,
                                provisional=row.provisional, calc_generation=gen))
    for model, rows in ((CalcTaskResult, ctr_rows), (CalcResult, cr_rows), (Ranking, rk_rows)):
        for i in range(0, len(rows), 500):
            db.execute(insert(model), rows[i:i + 500])
    r.calc_generation = gen
    r.calc_rule_version = rule_v
    summary = {"round_id": r.id, "calc_generation": gen, "rule_version": rule_v, "counts": dict(counts),
               "participants": len(evals)}
    audit(db, actor_id, "RECALCULATE", "round", r.id, after=summary, edition_id=r.edition_id)
    if commit:
        db.commit()
    return summary


def ensure_fresh(db: Session, round_id: int, actor_id: int | None) -> bool:
    """Recalculate when stale (reports call this). Returns True if a recalculation ran."""
    r = get_round(db, round_id)
    if r.status != "LOCKED" and is_stale(r):
        recalculate(db, round_id, actor_id)
        return True
    return False


def calc_status(db: Session, r: Round) -> dict:
    counts = dict(db.execute(select(CalcResult.outcome, func.count()).where(CalcResult.round_id == r.id)
                             .group_by(CalcResult.outcome)).all())
    last = db.scalar(select(func.max(CalcResult.computed_at)).where(CalcResult.round_id == r.id))
    return {"round_id": r.id, "status": r.status, "data_generation": r.data_generation,
            "calc_generation": r.calc_generation, "rule_version": r.rule_version,
            "calc_rule_version": r.calc_rule_version, "stale": is_stale(r), "computed_at": last, "counts": counts}


# -------------------------------------------------------------------------------- approvals
def approval_state(db: Session, r: Round, valid_only: bool = True) -> dict[int, RoundApproval]:
    state: dict[int, RoundApproval] = {}
    for a in db.scalars(select(RoundApproval).where(RoundApproval.round_id == r.id).order_by(RoundApproval.id)):
        if a.action in ("INVALIDATED", "REOPENED") and a.category_id is None:
            state.clear()
        elif a.action == "APPROVED" and a.category_id is not None:
            state[a.category_id] = a
        elif a.action in ("REJECTED", "INVALIDATED") and a.category_id is not None:
            state.pop(a.category_id, None)
    if valid_only:
        state = {c: a for c, a in state.items()
                 if a.calc_generation == r.data_generation and a.rule_version == r.rule_version}
    return state


def pending_resolutions(db: Session, r: Round, category_id: int) -> dict[int, dict]:
    """Coach decisions on ties / held participants, valid only for the current calculation."""
    row = db.scalar(select(RoundApproval).where(RoundApproval.round_id == r.id, RoundApproval.category_id == category_id,
                                                RoundApproval.action == "SUBMITTED")
                    .order_by(RoundApproval.id.desc()).limit(1))
    if row is None or is_stale(r) or row.calc_generation != r.calc_generation or row.rule_version != r.rule_version:
        return {}
    return {int(k): v for k, v in ((row.snapshot or {}).get("resolutions") or {}).items()}


# ---------------------------------------------------------------------------------- views
def _people(db: Session, enrollment_ids: list[int]) -> dict[int, dict]:
    if not enrollment_ids:
        return {}
    rows = db.execute(select(Enrollment.id, Enrollment.registration_no, Participant.full_name, College.name,
                             Enrollment.status)
                      .join(Participant, Participant.id == Enrollment.participant_id)
                      .join(College, College.id == Enrollment.college_id)
                      .where(Enrollment.id.in_(enrollment_ids))).all()
    return {i: {"registration_no": reg, "name": n, "college": c, "enrollment_status": st} for i, reg, n, c, st in rows}


def rankings_view(db: Session, r: Round, category_id: int | None = None) -> dict:
    tasks = task_specs(db, r.id)
    prof = current_profile(db, r.id)
    spec = profile_spec(prof) if prof else None
    cats = db.scalars(select(Category).where(Category.edition_id == r.edition_id).order_by(Category.sort_order)).all()
    if category_id:
        cats = [c for c in cats if c.id == category_id]
        if not cats:
            raise not_found("Category")
    cfgs = {c.category_id: c for c in db.scalars(select(RoundCategoryConfig).where(RoundCategoryConfig.round_id == r.id))}
    approvals = approval_state(db, r)
    calc_rows = db.scalars(select(CalcResult).where(CalcResult.round_id == r.id)).all()
    ranks = {k.enrollment_id: k for k in db.scalars(select(Ranking).where(Ranking.round_id == r.id))}
    ctr: dict[int, dict[int, CalcTaskResult]] = defaultdict(dict)
    for t in db.scalars(select(CalcTaskResult).where(CalcTaskResult.round_id == r.id)):
        ctr[t.enrollment_id][t.task_id] = t
    grades = {}
    if ctr:
        vids = [t.chosen_version_id for d in ctr.values() for t in d.values() if t.chosen_version_id and
                tasks.get(t.task_id) and tasks[t.task_id].measure == "GRADE"]
        if vids:
            grades = dict(db.execute(select(TaskResultVersion.id, TaskResultVersion.value_grade)
                                     .where(TaskResultVersion.id.in_(vids))).all())
    people = _people(db, [c.enrollment_id for c in calc_rows])
    out_cats = []
    for cat in cats:
        cfg = cfgs.get(cat.id)
        res = pending_resolutions(db, r, cat.id)
        groups = {"ranked": [], "incomplete": [], "disqualified": [], "not_eligible": []}
        for c in (x for x in calc_rows if x.category_id == cat.id):
            rk = ranks.get(c.enrollment_id)
            task_vals = {}
            for tid, t in ctr.get(c.enrollment_id, {}).items():
                g = grades.get(t.chosen_version_id) if t.chosen_version_id else None
                task_vals[str(tid)] = {
                    "raw": g if g is not None else dec_out(t.raw_value), "unit": t.raw_unit,
                    "adjusted": g if g is not None else dec_out(t.adjusted_value), "outcome": t.outcome,
                    "time_penalty_seconds": dec_out(t.time_penalty_seconds),
                    "points_deduction": dec_out(t.points_deduction), "percent_reduction": dec_out(t.percent_reduction),
                    "points_value": dec_out(t.points_value)}
            flags = {k: v for k, v in (c.flags or {}).items() if k not in ("version_ids", "penalty_revision_ids")}
            item = {"enrollment_id": c.enrollment_id, **people.get(c.enrollment_id, {}),
                    "rank": rk.rank_no if rk else None, "tie_group": rk.tie_group if rk else None,
                    "provisional": rk.provisional if rk else None, "outcome": c.outcome,
                    "raw_total": dec_out(c.raw_total), "time_penalty_seconds": dec_out(c.time_penalty_seconds),
                    "points_deduction": dec_out(c.points_deduction), "percent_reduction": dec_out(c.percent_reduction),
                    "final": dec_out(c.final_value), "unit": c.result_unit, "flags": flags, "tasks": task_vals,
                    "resolution": res.get(c.enrollment_id)}
            key = {"RANKED": "ranked", "INCOMPLETE": "incomplete", "DISQUALIFIED": "disqualified"}.get(
                c.outcome, "not_eligible")
            groups[key].append(item)
        groups["ranked"].sort(key=lambda i: (i["rank"] or 10**9, i["registration_no"] or ""))
        for k in ("incomplete", "disqualified", "not_eligible"):
            groups[k].sort(key=lambda i: i.get("registration_no") or "")
        warnings = []
        if cfg and cfg.qualify_count is not None and cfg.qualify_count > len(groups["ranked"]):
            warnings.append({"code": "N_EXCEEDS_RANKED",
                             "message": f"Qualify count {cfg.qualify_count} exceeds the {len(groups['ranked'])} "
                                        "ranked participants; everyone ranked qualifies"})
        appr = approvals.get(cat.id)
        out_cats.append({
            "category": {"id": cat.id, "code": cat.code, "name": cat.name},
            "config": {"qualify_count": cfg.qualify_count if cfg else None,
                       "cutoff_tie_policy": cfg.cutoff_tie_policy if cfg else None,
                       "row_version": cfg.row_version if cfg else None},
            "approval": ({"approved": True, "approval_id": appr.id, "actor_id": appr.actor_id,
                          "approved_at": appr.created_at} if appr else {"approved": False}),
            "ties_at_cut": sum(1 for i in groups["ranked"] if i["provisional"] == "TIE_AT_CUT"),
            "warnings": warnings, **groups,
        })
    return {
        "round": {"id": r.id, "code": r.code, "name": r.name, "status": r.status, "edition_id": r.edition_id,
                  "data_generation": r.data_generation, "calc_generation": r.calc_generation,
                  "rule_version": r.rule_version, "calc_rule_version": r.calc_rule_version, "stale": is_stale(r)},
        "result_unit": spec.result_unit if spec else None, "result_better": spec.result_better if spec else None,
        "tasks": [{"id": t.id, "code": t.code, "name": t.name, "unit": t.unit, "better": t.better,
                   "ranking": bool(spec and t.id in spec.ranking_task_ids)} for t in tasks.values()],
        "categories": out_cats,
    }


def explain(db: Session, r: Round, enrollment_id: int) -> dict:
    profile, tasks, rules = engine_config(db, r)
    inputs = load_inputs(db, r, only_enrollment=enrollment_id)
    if not inputs:
        raise not_found("Participant in this round")
    try:
        ev = evaluate(inputs[0], profile, tasks, rules)
    except NotConfigured as e:
        raise _config_error(e, enrollment_id) from None
    stored = db.scalar(select(CalcResult).where(CalcResult.round_id == r.id, CalcResult.enrollment_id == enrollment_id))
    rk = db.scalar(select(Ranking).where(Ranking.round_id == r.id, Ranking.enrollment_id == enrollment_id))
    return {"enrollment_id": enrollment_id, **_people(db, [enrollment_id]).get(enrollment_id, {}),
            "profile_version": profile.version, "rule_version": r.rule_version, "stale": is_stale(r),
            "stored": {"final": dec_out(stored.final_value), "outcome": stored.outcome,
                       "calc_generation": stored.calc_generation} if stored else None,
            "rank": {"rank": rk.rank_no, "tie_group": rk.tie_group, "provisional": rk.provisional,
                     "tiebreak_trace": rk.tiebreak_trace} if rk else None,
            "evaluation": evaluation_dict(ev, tasks)}


def has_results(db: Session, round_id: int) -> bool:
    return bool(db.scalar(select(func.count()).select_from(ResultCell).where(ResultCell.round_id == round_id)))
