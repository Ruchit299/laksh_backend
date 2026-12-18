"""Round, task, grade-scale and category-rule configuration + round lifecycle (W5)."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError
from app.domains.rounds.schemas import MEASURE_UNIT
from app.models import (
    Category, Enrollment, GradeScale, PenaltyAlias, PenaltyEvent, PenaltyRule, ResultCell, Round,
    RoundCategoryConfig, RoundParticipant, ScoringProfile, Task, TaskCategoryRule, TaskResultVersion,
)
from app.services.audit import audit, snapshot
from app.services.common import bump_rules, dec_out, lock_round


# ------------------------------------------------------------------ helpers
def round_has_results(db: Session, round_id: int) -> bool:
    return bool(db.scalar(select(func.count()).select_from(ResultCell).where(ResultCell.round_id == round_id)))


def task_has_results(db: Session, task_id: int) -> bool:
    return bool(db.scalar(select(func.count()).select_from(ResultCell).where(ResultCell.task_id == task_id)))


def ensure_not_locked(r: Round) -> None:
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")


def config_change(db: Session, r: Round, p: Principal, reason: str | None, what: str) -> None:
    """Every configuration change: not locked; reason required once results exist; bump rule_version."""
    ensure_not_locked(r)
    if round_has_results(db, r.id) and not (reason and reason.strip()):
        raise AppError("VALIDATION_FAILED", "A reason is required to change configuration after results exist")
    bump_rules(db, r, p.user_id, (reason or what).strip()[:500])


def readiness(db: Session, r: Round) -> list[dict]:
    try:
        from app.domains.scoring.config_check import round_readiness
    except ImportError:
        return [{"code": "READINESS_CHECK_UNAVAILABLE", "message": "Scoring configuration check is not available"}]
    return list(round_readiness(db, r))


def ensure_category_configs(db: Session, r: Round) -> None:
    have = set(db.scalars(select(RoundCategoryConfig.category_id).where(RoundCategoryConfig.round_id == r.id)))
    for c in db.scalars(select(Category).where(Category.edition_id == r.edition_id)):
        if c.id not in have:
            db.add(RoundCategoryConfig(round_id=r.id, category_id=c.id))
    db.flush()


# ------------------------------------------------------------------ output
def task_out(db: Session, t: Task) -> dict:
    grades = db.scalars(select(GradeScale).where(GradeScale.task_id == t.id).order_by(GradeScale.ordinal)).all()
    rules = db.scalars(select(TaskCategoryRule).where(TaskCategoryRule.task_id == t.id)).all()
    return {
        "id": t.id, "round_id": t.round_id, "code": t.code, "name": t.name, "measure": t.measure, "unit": t.unit,
        "better": t.better, "max_attempts": t.max_attempts, "attempt_policy": t.attempt_policy,
        "min_valid": dec_out(t.min_valid), "max_valid": dec_out(t.max_valid), "decimals": t.decimals,
        "counts_toward_rank": t.counts_toward_rank, "sort_order": t.sort_order, "row_version": t.row_version,
        "has_results": task_has_results(db, t.id),
        "grades": [{"grade": g.grade, "ordinal": g.ordinal, "points": dec_out(g.points)} for g in grades],
        "category_rules": [{"category_id": x.category_id, "min_valid": dec_out(x.min_valid),
                            "max_valid": dec_out(x.max_valid), "min_standard": dec_out(x.min_standard),
                            "max_standard": dec_out(x.max_standard)} for x in rules],
    }


def round_summary(r: Round) -> dict:
    return {
        "id": r.id, "edition_id": r.edition_id, "seq": r.seq, "code": r.code, "name": r.name, "kind": r.kind,
        "status": r.status, "rule_version": r.rule_version, "data_generation": r.data_generation,
        "calc_generation": r.calc_generation, "calc_stale": r.calc_generation != r.data_generation
        or r.calc_rule_version != r.rule_version, "locked_at": r.locked_at, "row_version": r.row_version,
    }


def round_out(db: Session, r: Round) -> dict:
    tasks = db.scalars(select(Task).where(Task.round_id == r.id).order_by(Task.sort_order, Task.id)).all()
    cfgs = db.execute(select(RoundCategoryConfig, Category).join(Category, Category.id == RoundCategoryConfig.category_id)
                      .where(RoundCategoryConfig.round_id == r.id).order_by(Category.sort_order)).all()
    profile = db.scalar(select(ScoringProfile).where(ScoringProfile.round_id == r.id)
                        .order_by(ScoringProfile.version.desc()).limit(1))
    return {
        **round_summary(r),
        "has_results": round_has_results(db, r.id),
        "tasks": [task_out(db, t) for t in tasks],
        "category_configs": [{"category_id": c.id, "category_code": c.code, "category_name": c.name,
                              "qualify_count": cfg.qualify_count, "cutoff_tie_policy": cfg.cutoff_tie_policy,
                              "row_version": cfg.row_version} for cfg, c in cfgs],
        "scoring_profile_version": profile.version if profile else None,
        "participant_count": db.scalar(select(func.count()).select_from(RoundParticipant)
                                       .where(RoundParticipant.round_id == r.id)) or 0,
        "readiness": readiness(db, r),
    }


# ------------------------------------------------------------------ lifecycle
TRANSITIONS = {
    "open": ("DRAFT", "OPEN"),
    "close-entry": ("OPEN", "ENTRY_CLOSED"),
    "reopen-entry": ("ENTRY_CLOSED", "OPEN"),
    "submit-review": ("ENTRY_CLOSED", "UNDER_REVIEW"),
}


def transition(db: Session, p: Principal, round_id: int, action: str, reason: str | None) -> Round:
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id)
    src, dst = TRANSITIONS[action]
    ensure_not_locked(r)
    if r.status != src:
        raise AppError("INVALID_STATE", f"Round is {r.status}; '{action}' needs {src}")
    if action == "open":
        issues = readiness(db, r)
        if issues:
            raise AppError("CONFIG_INCOMPLETE", "Round configuration is incomplete", issues)
    if action == "submit-review":
        proposed = db.scalar(select(func.count()).select_from(PenaltyEvent).where(
            PenaltyEvent.round_id == r.id, PenaltyEvent.current_status == "PROPOSED")) or 0
        if proposed:
            raise AppError("INVALID_STATE", f"{proposed} proposed penalties still need review", {"proposed": proposed})
    before = r.status
    r.status = dst
    r.row_version += 1
    r.updated_by = p.user_id
    audit(db, p.user_id, f"ROUND_{action.upper().replace('-', '_')}", "round", r.id,
          before={"status": before}, after={"status": dst}, reason=reason, edition_id=r.edition_id)
    db.commit()
    return r


def seed_participants(db: Session, p: Principal, round_id: int) -> int:
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id)
    ensure_not_locked(r)
    if r.seq != 1:
        raise AppError("BUSINESS_RULE", "Only the first round is seeded from enrollments; later rounds come from promotion")
    have = set(db.scalars(select(RoundParticipant.enrollment_id).where(RoundParticipant.round_id == r.id)))
    added = 0
    for e in db.scalars(select(Enrollment).where(Enrollment.edition_id == r.edition_id,
                                                 Enrollment.status.in_(("ACTIVE", "REGISTERED")))):
        if e.id not in have:
            db.add(RoundParticipant(round_id=r.id, enrollment_id=e.id, status="ELIGIBLE", source="SEED",
                                    created_by=p.user_id))
            added += 1
    if added:
        r.data_generation += 1
        audit(db, p.user_id, "SEED_PARTICIPANTS", "round", r.id, after={"added": added}, edition_id=r.edition_id)
    db.commit()
    return added


# ------------------------------------------------------------------ tasks
def check_measure_unit(measure: str, unit: str) -> None:
    if MEASURE_UNIT[measure] != unit:
        raise AppError("VALIDATION_FAILED", f"Measure {measure} requires unit {MEASURE_UNIT[measure]}, not {unit}")


def check_range(lo: Decimal | None, hi: Decimal | None, label: str = "valid range") -> None:
    if lo is not None and hi is not None and lo > hi:
        raise AppError("VALIDATION_FAILED", f"Minimum of {label} is greater than maximum")


def task_in_use(db: Session, t: Task) -> list[str]:
    uses = []
    if db.scalar(select(func.count()).select_from(PenaltyRule).where(PenaltyRule.task_id == t.id)):
        uses.append("penalty rules")
    if db.scalar(select(func.count()).select_from(PenaltyEvent).where(PenaltyEvent.task_id == t.id)):
        uses.append("penalty events")
    if db.scalar(select(func.count()).select_from(PenaltyAlias).where(PenaltyAlias.task_hint_id == t.id)):
        uses.append("penalty aliases")
    for prof in db.scalars(select(ScoringProfile).where(ScoringProfile.round_id == t.round_id)):
        if t.id in (prof.ranking_task_ids or []):
            uses.append(f"scoring profile v{prof.version}")
            break
    return uses


def grade_values_in_use(db: Session, task_id: int) -> set[str]:
    return set(db.scalars(select(TaskResultVersion.value_grade).join(ResultCell, ResultCell.id == TaskResultVersion.cell_id)
                          .where(ResultCell.task_id == task_id, TaskResultVersion.value_grade.is_not(None))))


def replace_grades(db: Session, t: Task, grades) -> None:
    if t.measure != "GRADE":
        raise AppError("VALIDATION_FAILED", "Grade scales apply only to GRADE tasks")
    names = [g.grade.strip().upper() for g in grades]
    if len(set(names)) != len(names) or len({g.ordinal for g in grades}) != len(grades):
        raise AppError("VALIDATION_FAILED", "Grades and ordinals must be unique")
    missing = grade_values_in_use(db, t.id) - set(names)
    if missing:
        raise AppError("BUSINESS_RULE", "Grades already used in results cannot be removed", {"grades": sorted(missing)})
    db.execute(delete(GradeScale).where(GradeScale.task_id == t.id))
    db.flush()
    for g, name in zip(grades, names):
        db.add(GradeScale(task_id=t.id, grade=name, ordinal=g.ordinal, points=g.points))


def replace_category_rules(db: Session, t: Task, r: Round, rules) -> None:
    ids = [x.category_id for x in rules]
    if len(set(ids)) != len(ids):
        raise AppError("VALIDATION_FAILED", "Each category may appear once")
    valid = set(db.scalars(select(Category.id).where(Category.edition_id == r.edition_id)))
    for x in rules:
        if x.category_id not in valid:
            raise AppError("VALIDATION_FAILED", "Category does not belong to this edition")
        check_range(x.min_valid, x.max_valid)
        check_range(x.min_standard, x.max_standard, "standard")
    db.execute(delete(TaskCategoryRule).where(TaskCategoryRule.task_id == t.id))
    db.flush()
    for x in rules:
        db.add(TaskCategoryRule(task_id=t.id, **x.model_dump()))


def task_snapshot(t: Task) -> dict:
    return snapshot(t)
