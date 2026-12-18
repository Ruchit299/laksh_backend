"""Scoring profiles, penalty rules, recalculation, calc status, rankings and explain."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.deps import require, require_any
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.scoring import service as sv
from app.engine.evaluate import evaluate
from app.engine.explain import evaluation_dict
from app.engine.types import AttemptValue, ParticipantInput, PenaltyInput, ProfileSpec, RuleSpec
from app.engine.units import NotConfigured
from app.engine.validate import decision_issues, rule_issues, validate_profile
from app.models import PenaltyRule, PenaltyType, ScoringProfile, Task
from app.services.audit import audit
from app.services.common import bump_rules, dec_out, edition_writable, lock_round

router = APIRouter(tags=["scoring"])
READ_CONFIG = require_any("rounds.manage", "results.read", "rankings.read")


class ProfileIn(TrimmedModel):
    result_unit: Literal["SECONDS", "POINTS"]
    result_better: Literal["LOWER", "HIGHER"]
    aggregate: Literal["SUM", "WEIGHTED_POINTS", "EXPRESSION"]
    ranking_task_ids: list[int] = Field(min_length=1)
    expression: str | None = Field(default=None, max_length=500)
    conversions: dict[str, dict[str, Any]] | None = None
    tiebreak: list[dict[str, Any]] | None = None
    incomplete_policy: Literal["HOLD", "EXCLUDE", "FIXED_VALUE"] = "HOLD"
    fixed_value: Decimal | None = None
    percent_base: Literal["RAW", "AFTER_ABSOLUTE"] | None = None
    percent_combine: Literal["ADDITIVE", "COMPOUND"] | None = None
    points_floor_zero: bool | None = None
    rounding: dict[str, Any] | None = None
    reason: str | None = Field(default=None, max_length=500)

    def spec(self, version: int = 0) -> ProfileSpec:
        return ProfileSpec(
            result_unit=self.result_unit, result_better=self.result_better, aggregate=self.aggregate,
            ranking_task_ids=tuple(self.ranking_task_ids), expression=self.expression,
            conversions={str(k): v for k, v in (self.conversions or {}).items()}, tiebreak=tuple(self.tiebreak or ()),
            incomplete_policy=self.incomplete_policy, fixed_value=self.fixed_value, percent_base=self.percent_base,
            percent_combine=self.percent_combine, points_floor_zero=self.points_floor_zero, rounding=self.rounding,
            version=version)


class SamplePenalty(TrimmedModel):
    penalty_type_id: int
    task_id: int | None = None
    count: int = Field(1, ge=1, le=99)


class Sample(TrimmedModel):
    label: str | None = Field(default=None, max_length=60)
    values: dict[str, str]  # task code -> "7.37" | grade "S" | status "FOUL"/"DNS"/"DNF"/"DQ"
    penalties: list[SamplePenalty] = []


class ValidateIn(TrimmedModel):
    profile: ProfileIn | None = None  # None -> current profile
    samples: list[Sample] = Field(default_factory=list, max_length=20)


class RuleIn(TrimmedModel):
    penalty_type_id: int
    target: Literal["TASK", "ROUND_TOTAL"]
    task_id: int | None = None
    value: Decimal | None = None
    max_count: int | None = None
    dq_scope: Literal["TASK", "ROUND"] | None = None


class RulesIn(TrimmedModel):
    rules: list[RuleIn] = Field(max_length=200)
    reason: str | None = Field(default=None, max_length=500)


def profile_out(row: ScoringProfile | None) -> dict | None:
    if row is None:
        return None
    return {"id": row.id, "round_id": row.round_id, "version": row.version, "result_unit": row.result_unit,
            "result_better": row.result_better, "aggregate": row.aggregate, "expression": row.expression,
            "conversions": row.conversions, "ranking_task_ids": row.ranking_task_ids, "tiebreak": row.tiebreak,
            "incomplete_policy": row.incomplete_policy, "fixed_value": dec_out(row.fixed_value),
            "percent_base": row.percent_base, "percent_combine": row.percent_combine,
            "points_floor_zero": row.points_floor_zero, "rounding": row.rounding, "created_by": row.created_by,
            "created_at": row.created_at}


def _errors_to_app_error(errs: list[dict]) -> AppError:
    if any(e["code"] == "EXPRESSION_TYPE_ERROR" for e in errs):
        return AppError("EXPRESSION_TYPE_ERROR", errs[0]["message"], errs)
    return AppError("VALIDATION_FAILED", errs[0]["message"], errs)


def _require_reason_if_results(db: Session, round_id: int, reason: str | None) -> None:
    if sv.has_results(db, round_id) and (not reason or len(reason.strip()) < 3):
        raise AppError("VALIDATION_FAILED", "Results already exist; a reason is required for this change")


# ------------------------------------------------------------------------------------ profiles
@router.get("/rounds/{round_id}/scoring-profiles")
def list_profiles(round_id: int, p: Principal = Depends(READ_CONFIG), db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    rows = db.scalars(select(ScoringProfile).where(ScoringProfile.round_id == r.id)
                      .order_by(ScoringProfile.version.desc())).all()
    return {"current": profile_out(rows[0]) if rows else None, "versions": [profile_out(x) for x in rows]}


@router.post("/rounds/{round_id}/scoring-profiles", status_code=201)
def create_profile(round_id: int, body: ProfileIn, p: Principal = Depends(require("rounds.manage")),
                   db: Session = Depends(get_db)):
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id, round_id=r.id)
    edition_writable(db, r.edition_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")
    if body.incomplete_policy != "HOLD":
        raise AppError("CONFIG_INCOMPLETE", f"Incomplete policy {body.incomplete_policy} is unavailable until "
                                            "decision D5 is made; use HOLD")
    tasks = sv.task_specs(db, r.id)
    spec = body.spec()
    if errs := validate_profile(spec, tasks):
        raise _errors_to_app_error(errs)
    _require_reason_if_results(db, r.id, body.reason)
    version = (db.scalar(select(func.max(ScoringProfile.version)).where(ScoringProfile.round_id == r.id)) or 0) + 1
    row = ScoringProfile(
        round_id=r.id, version=version, result_unit=body.result_unit, result_better=body.result_better,
        aggregate=body.aggregate, expression=body.expression,
        conversions={str(k): v for k, v in body.conversions.items()} if body.conversions else None,
        ranking_task_ids=body.ranking_task_ids, tiebreak=body.tiebreak or None,
        incomplete_policy=body.incomplete_policy, fixed_value=body.fixed_value, percent_base=body.percent_base,
        percent_combine=body.percent_combine, points_floor_zero=body.points_floor_zero, rounding=body.rounding,
        created_by=p.user_id)
    db.add(row)
    bump_rules(db, r, p.user_id, body.reason or "scoring profile changed")
    db.flush()
    audit(db, p.user_id, "CREATE_VERSION", "scoring_profile", row.id, after=profile_out(row), reason=body.reason,
          edition_id=r.edition_id)
    warnings = decision_issues(spec, tasks)
    for rr, rs in zip(sv.current_rules(db, r.id), sv.rule_specs(db, sv.current_rules(db, r.id)), strict=True):
        warnings += [{**i, "rule_id": rr.id} for i in rule_issues(rs, tasks.get(rs.task_id) if rs.task_id else None,
                                                                  spec)]
    db.commit()
    return {"profile": profile_out(row), "warnings": warnings, "rule_version": r.rule_version}


def _sample_input(sample: Sample, tasks, idx: int) -> ParticipantInput:
    by_code = {t.code: t for t in tasks.values()}
    p = ParticipantInput(enrollment_id=-(idx + 1), category_id=0)
    for code, raw in sample.values.items():
        t = by_code.get(code)
        if t is None:
            raise AppError("VALIDATION_FAILED", f"Unknown task code {code}")
        raw = (raw or "").strip()
        if raw.upper() in ("FOUL", "DNS", "DNF", "DQ"):
            av = AttemptValue(None, 1, raw.upper())
        elif t.measure == "GRADE":
            av = AttemptValue(None, 1, "OK", value_grade=raw.upper())
        else:
            try:
                av = AttemptValue(None, 1, "OK", value_num=Decimal(raw))
            except Exception:  # noqa: BLE001
                raise AppError("VALIDATION_FAILED", f"{code}: '{raw}' is not a number") from None
        p.attempts[t.id] = [av]
    p.penalties = [PenaltyInput(None, None, x.penalty_type_id, x.task_id, x.count) for x in sample.penalties]
    return p


@router.post("/rounds/{round_id}/scoring-profiles/validate")
def validate_profile_endpoint(round_id: int, body: ValidateIn, p: Principal = Depends(READ_CONFIG),
                              db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    tasks = sv.task_specs(db, r.id)
    if body.profile is not None:
        spec = body.profile.spec()
    else:
        row = sv.current_profile(db, r.id)
        if row is None:
            raise AppError("CONFIG_INCOMPLETE", "No scoring profile to validate")
        spec = sv.profile_spec(row)
    errors = validate_profile(spec, tasks)
    decisions = decision_issues(spec, tasks)
    rules_rows = sv.current_rules(db, r.id)
    rules = sv.rule_specs(db, rules_rows)
    r_issues = []
    for rr, rs in zip(rules_rows, rules, strict=True):
        r_issues += [{**i, "rule_id": rr.id} for i in rule_issues(rs, tasks.get(rs.task_id) if rs.task_id else None,
                                                                  spec)]
    dry = []
    if not errors:
        if body.samples:
            inputs = [(s.label or f"Sample {i + 1}", _sample_input(s, tasks, i)) for i, s in enumerate(body.samples)]
        else:
            inputs = [(f"Enrollment {x.enrollment_id}", x) for x in sv.load_inputs(db, r)[:5]]
        for label, inp in inputs:
            inp.eligible = True
            try:
                ev = evaluate(inp, spec, tasks, rules)
                dry.append({"label": label, "ok": True, "outcome": ev.outcome, "final": dec_out(ev.final),
                            "unit": spec.result_unit, "evaluation": evaluation_dict(ev, tasks)})
            except NotConfigured as e:
                dry.append({"label": label, "ok": False, "error": {"code": e.code, "message": e.message}})
    return {"valid": not errors, "errors": errors, "decision_issues": decisions, "rule_issues": r_issues,
            "dry_run": dry}


# ---------------------------------------------------------------------------------- penalty rules
def rule_out(row: PenaltyRule, ptype: PenaltyType | None, task_code: str | None) -> dict:
    return {"id": row.id, "rule_version": row.rule_version, "penalty_type_id": row.penalty_type_id,
            "penalty_code": ptype.code if ptype else None, "penalty_label": ptype.label if ptype else None,
            "effect": ptype.effect if ptype else None, "value_unit": ptype.value_unit if ptype else None,
            "target": row.target, "task_id": row.task_id, "task_code": task_code, "value": dec_out(row.value),
            "max_count": row.max_count, "dq_scope": row.dq_scope, "created_by": row.created_by,
            "created_at": row.created_at}


@router.get("/rounds/{round_id}/penalty-rules")
def get_rules(round_id: int, p: Principal = Depends(READ_CONFIG), db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    rows = sv.current_rules(db, r.id)
    types = {t.id: t for t in db.scalars(select(PenaltyType).where(PenaltyType.edition_id == r.edition_id))}
    codes = dict(db.execute(select(Task.id, Task.code).where(Task.round_id == r.id)).all())
    versions = db.execute(select(PenaltyRule.rule_version, func.count(), func.min(PenaltyRule.created_at))
                          .where(PenaltyRule.round_id == r.id).group_by(PenaltyRule.rule_version)
                          .order_by(PenaltyRule.rule_version.desc())).all()
    tasks = sv.task_specs(db, r.id)
    prof = sv.current_profile(db, r.id)
    spec = sv.profile_spec(prof) if prof else None
    issues = []
    for rr, rs in zip(rows, sv.rule_specs(db, rows), strict=True):
        issues += [{**i, "rule_id": rr.id} for i in rule_issues(rs, tasks.get(rs.task_id) if rs.task_id else None,
                                                                spec)]
    return {"rule_version": sv.current_rule_version(db, r.id),
            "rules": [rule_out(x, types.get(x.penalty_type_id), codes.get(x.task_id)) for x in rows],
            "issues": issues,
            "versions": [{"rule_version": v, "rules": c, "created_at": at} for v, c, at in versions]}


@router.post("/rounds/{round_id}/penalty-rules", status_code=201)
def save_rules(round_id: int, body: RulesIn, p: Principal = Depends(require("rounds.manage")),
               db: Session = Depends(get_db)):
    r = lock_round(db, round_id)
    p.check("rounds.manage", edition_id=r.edition_id, round_id=r.id)
    edition_writable(db, r.edition_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")
    tasks = sv.task_specs(db, r.id)
    prof = sv.current_profile(db, r.id)
    spec = sv.profile_spec(prof) if prof else None
    types = {t.id: t for t in db.scalars(select(PenaltyType).where(PenaltyType.edition_id == r.edition_id))}
    seen = set()
    errors = []
    for i, x in enumerate(body.rules):
        pt = types.get(x.penalty_type_id)
        if pt is None:
            raise AppError("VALIDATION_FAILED", f"Rule {i + 1}: unknown penalty type for this edition")
        if x.target == "TASK" and (x.task_id is None or x.task_id not in tasks):
            raise AppError("VALIDATION_FAILED", f"Rule {i + 1}: choose a task of this round")
        if x.target == "ROUND_TOTAL" and x.task_id is not None:
            raise AppError("VALIDATION_FAILED", f"Rule {i + 1}: a round-total rule has no task")
        key = (x.penalty_type_id, x.task_id or 0)
        if key in seen:
            raise AppError("VALIDATION_FAILED", f"Rule {i + 1}: duplicate rule for {pt.code}")
        seen.add(key)
        rs = RuleSpec(penalty_type_id=pt.id, code=pt.code, effect=pt.effect, value_unit=pt.value_unit,
                      target=x.target, task_id=x.task_id, value=x.value, max_count=x.max_count, dq_scope=x.dq_scope)
        for issue in rule_issues(rs, tasks.get(x.task_id) if x.task_id else None, spec):
            if issue["code"] == "CONFIG_INCOMPLETE" and issue["message"].endswith("no value configured"):
                continue  # a rule may be saved without a value; the round cannot OPEN until it has one
            errors.append({**issue, "index": i})
    if errors:
        code = next((e["code"] for e in errors if e["code"] in ("INCOMPATIBLE_PENALTY_UNIT", "CONFIG_INCOMPLETE",
                                                                  "VALUE_OUT_OF_RANGE")), "VALIDATION_FAILED")
        raise AppError(code, errors[0]["message"], errors)
    _require_reason_if_results(db, r.id, body.reason)
    bump_rules(db, r, p.user_id, body.reason or "penalty rules changed")
    rows = []
    for x in body.rules:
        row = PenaltyRule(round_id=r.id, rule_version=r.rule_version, penalty_type_id=x.penalty_type_id,
                          target=x.target, task_id=x.task_id, task_key=x.task_id or 0, value=x.value,
                          max_count=x.max_count, dq_scope=x.dq_scope, created_by=p.user_id)
        db.add(row)
        rows.append(row)
    db.flush()
    codes = {t.id: t.code for t in tasks.values()}
    out = [rule_out(x, types.get(x.penalty_type_id), codes.get(x.task_id)) for x in rows]
    # pointer to the active rule set (an empty set is a valid set too)
    audit(db, p.user_id, "SET", sv.RULE_SET_ENTITY, r.id, after={"rule_version": r.rule_version, "rules": out},
          reason=body.reason, edition_id=r.edition_id)
    db.commit()
    return {"rule_version": r.rule_version, "rules": out}


# ------------------------------------------------------------------------- calculation + views
@router.post("/rounds/{round_id}/recalculate")
def recalculate(round_id: int, p: Principal = Depends(require("results.recalculate")), db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    p.check("results.recalculate", edition_id=r.edition_id, round_id=r.id)
    sv.recalculate(db, round_id, p.user_id)
    return sv.calc_status(db, sv.get_round(db, round_id))


@router.get("/rounds/{round_id}/calc-status")
def calc_status(round_id: int, p: Principal = Depends(require_any("results.read", "rankings.read")),
                db: Session = Depends(get_db)):
    return sv.calc_status(db, sv.get_round(db, round_id))


@router.get("/rounds/{round_id}/rankings")
def rankings(round_id: int, category_id: int | None = None, p: Principal = Depends(require("rankings.read")),
             db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    p.check("rankings.read", edition_id=r.edition_id, round_id=r.id, category_id=category_id)
    return sv.rankings_view(db, r, category_id)


@router.get("/rounds/{round_id}/rankings/{enrollment_id}/explain")
def explain(round_id: int, enrollment_id: int, p: Principal = Depends(require("rankings.read")),
            db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    return sv.explain(db, r, enrollment_id)
