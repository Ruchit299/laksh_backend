"""Configuration validation: profile unit checks, rule compatibility and features waiting for decisions."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.engine import expression
from app.engine.aggregate import CONVERSION_TYPES, conversion_for
from app.engine.penalties import ROUNDING_MODES, percent_ready, rule_compat
from app.engine.types import EFFECT_VALUE_UNIT, ProfileSpec, RuleSpec, TaskSpec
from app.engine.units import UnitError


def _err(code: str, message: str, **extra) -> dict:
    return {"code": code, "message": message, **extra}


def validate_rounding(rounding) -> str | None:
    if rounding is None:
        return None
    if not isinstance(rounding, dict) or rounding.get("mode") not in ROUNDING_MODES:
        return f"rounding.mode must be one of {', '.join(ROUNDING_MODES)}"
    places = rounding.get("places")
    if not isinstance(places, int) or isinstance(places, bool) or not 0 <= places <= 3:
        return "rounding.places must be an integer 0-3"
    return None


def validate_profile(profile: ProfileSpec, tasks: dict[int, TaskSpec]) -> list[dict]:
    """Structural and unit errors. Empty list = the profile type-checks."""
    errs: list[dict] = []
    if profile.result_unit not in ("SECONDS", "POINTS"):
        errs.append(_err("VALIDATION_FAILED", "result_unit must be SECONDS or POINTS"))
    if profile.result_better not in ("LOWER", "HIGHER"):
        errs.append(_err("VALIDATION_FAILED", "result_better must be LOWER or HIGHER"))
    if profile.aggregate not in ("SUM", "WEIGHTED_POINTS", "EXPRESSION"):
        errs.append(_err("VALIDATION_FAILED", "aggregate must be SUM, WEIGHTED_POINTS or EXPRESSION"))
    ids = list(profile.ranking_task_ids)
    if not ids:
        errs.append(_err("VALIDATION_FAILED", "at least one ranking task is required"))
    if len(set(ids)) != len(ids):
        errs.append(_err("VALIDATION_FAILED", "ranking tasks must be unique"))
    unknown = [i for i in ids if i not in tasks]
    if unknown:
        errs.append(_err("VALIDATION_FAILED", f"ranking tasks {unknown} do not belong to this round"))
    if errs:
        return errs
    for tid in ids:
        if not tasks[tid].counts_toward_rank:
            errs.append(_err("VALIDATION_FAILED", f"task {tasks[tid].code} is not marked 'counts toward rank'",
                             task_id=tid))
    if profile.aggregate == "SUM":
        for tid in ids:
            t = tasks[tid]
            if t.unit != profile.result_unit:
                errs.append(_err("EXPRESSION_TYPE_ERROR",
                                 f"SUM needs all ranking tasks in {profile.result_unit}; {t.code} is {t.unit}",
                                 task_id=tid))
            elif t.better != profile.result_better:
                errs.append(_err("EXPRESSION_TYPE_ERROR",
                                 f"{t.code} is {t.better.lower()}-is-better but the result is "
                                 f"{profile.result_better.lower()}-is-better", task_id=tid))
    elif profile.aggregate == "WEIGHTED_POINTS":
        if profile.result_unit != "POINTS":
            errs.append(_err("EXPRESSION_TYPE_ERROR", "WEIGHTED_POINTS needs result unit POINTS"))
        for tid in ids:
            t = tasks[tid]
            conv = conversion_for(profile, tid)
            if conv is None:
                if t.unit != "POINTS":
                    errs.append(_err("VALIDATION_FAILED", f"{t.code} ({t.unit}) needs a points conversion",
                                     task_id=tid))
                continue
            kind = conv.get("type")
            if kind not in CONVERSION_TYPES:
                errs.append(_err("VALIDATION_FAILED", f"{t.code}: conversion type must be one of {CONVERSION_TYPES}"))
                continue
            if kind == "grade_points" and t.measure != "GRADE":
                errs.append(_err("EXPRESSION_TYPE_ERROR", f"{t.code}: grade_points only for grade tasks"))
            if kind in ("table", "linear") and t.measure == "GRADE":
                errs.append(_err("EXPRESSION_TYPE_ERROR", f"{t.code}: grades are ordinal; use grade_points"))
            if kind == "identity" and t.unit != "POINTS":
                errs.append(_err("EXPRESSION_TYPE_ERROR", f"{t.code}: identity needs a POINTS task"))
            try:
                if kind == "table":
                    rows = conv.get("rows")
                    if not rows:
                        raise ValueError
                    for r in rows:
                        if len(r) != 3 or r[2] is None:
                            raise ValueError
                        for x in r:
                            if x is not None:
                                Decimal(str(x))
                if kind == "linear":
                    Decimal(str(conv["a"]))
                    Decimal(str(conv.get("b", 0)))
                if conv.get("weight") is not None:
                    Decimal(str(conv["weight"]))
            except (ValueError, KeyError, InvalidOperation, TypeError):
                errs.append(_err("VALIDATION_FAILED", f"{t.code}: conversion parameters are invalid"))
    elif profile.aggregate == "EXPRESSION":
        try:
            used = expression.names(profile.expression or "")
            codes = {tasks[t].code for t in ids}
            extra = used - codes
            if extra:
                errs.append(_err("EXPRESSION_TYPE_ERROR", f"expression uses non-ranking codes {sorted(extra)}"))
            else:
                u = expression.typecheck(profile.expression or "", {tasks[t].code: tasks[t].unit for t in ids})
                if u.value != profile.result_unit:
                    errs.append(_err("EXPRESSION_TYPE_ERROR",
                                     f"expression result is {u.value}, expected {profile.result_unit}"))
        except (expression.ExpressionError, UnitError) as e:
            errs.append(_err("EXPRESSION_TYPE_ERROR", str(e)))
    seen = set()
    for tb in profile.tiebreak or ():
        key = (tb.get("type"), tb.get("task_id"))
        if key in seen:
            errs.append(_err("VALIDATION_FAILED", "duplicate tie-break key"))
        seen.add(key)
        if tb.get("type") == "task":
            if tb.get("task_id") not in ids:
                errs.append(_err("VALIDATION_FAILED", "tie-break task must be a ranking task"))
        elif tb.get("type") != "raw_total":
            errs.append(_err("VALIDATION_FAILED", "tie-break type must be 'task' or 'raw_total'"))
    if profile.incomplete_policy not in ("HOLD", "EXCLUDE", "FIXED_VALUE"):
        errs.append(_err("VALIDATION_FAILED", "incomplete_policy must be HOLD, EXCLUDE or FIXED_VALUE"))
    if profile.percent_base not in (None, "RAW", "AFTER_ABSOLUTE"):
        errs.append(_err("VALIDATION_FAILED", "percent_base must be RAW or AFTER_ABSOLUTE"))
    if profile.percent_combine not in (None, "ADDITIVE", "COMPOUND"):
        errs.append(_err("VALIDATION_FAILED", "percent_combine must be ADDITIVE or COMPOUND"))
    if e := validate_rounding(profile.rounding):
        errs.append(_err("VALIDATION_FAILED", e))
    return errs


def decision_issues(profile: ProfileSpec, tasks: dict[int, TaskSpec]) -> list[dict]:
    """Features that need an undecided business rule (they block OPEN, never silently default)."""
    out: list[dict] = []
    if profile.incomplete_policy != "HOLD":
        out.append(_err("CONFIG_INCOMPLETE", f"Incomplete policy {profile.incomplete_policy} is unavailable until "
                                             "decision D5; use HOLD"))
    for tid in profile.ranking_task_ids:
        t = tasks.get(tid)
        if t is None:
            continue
        if t.attempt_policy == "AVERAGE":
            out.append(_err("CONFIG_INCOMPLETE", f"{t.code}: AVERAGE attempts need rounding decision D10",
                            task_id=tid))
        if profile.aggregate == "WEIGHTED_POINTS":
            conv = conversion_for(profile, tid)
            if conv and conv.get("type") == "grade_points":
                missing = [g for g, p in t.grade_points.items() if p is None] or ([] if t.grades else ["(no grades)"])
                if missing:
                    out.append(_err("CONFIG_INCOMPLETE", f"{t.code}: grades {missing} have no points (D9)",
                                    task_id=tid))
    if profile.expression and "round(" in profile.expression and not profile.rounding:
        out.append(_err("CONFIG_INCOMPLETE", "round() in the expression needs the rounding mode decided (D10)"))
    return out


def rule_issues(rule: RuleSpec, task: TaskSpec | None, profile: ProfileSpec | None) -> list[dict]:
    out: list[dict] = []
    if EFFECT_VALUE_UNIT.get(rule.effect) != rule.value_unit:
        out.append(_err("INCOMPATIBLE_PENALTY_UNIT", f"{rule.code}: effect {rule.effect} must use "
                                                     f"{EFFECT_VALUE_UNIT.get(rule.effect)}"))
    if err := rule_compat(rule, task, profile):
        out.append(_err("INCOMPATIBLE_PENALTY_UNIT", f"{rule.code}: {err}", penalty_type_id=rule.penalty_type_id,
                        task_id=rule.task_id))
    if rule.effect == "DISQUALIFY":
        if rule.value is not None:
            out.append(_err("VALIDATION_FAILED", f"{rule.code}: DISQUALIFY has no value"))
        if rule.dq_scope not in ("TASK", "ROUND"):
            out.append(_err("CONFIG_INCOMPLETE", f"{rule.code}: DISQUALIFY scope (task or round) is decision D11"))
        elif rule.dq_scope == "TASK" and rule.target != "TASK":
            out.append(_err("VALIDATION_FAILED", f"{rule.code}: task-scope DISQUALIFY needs a task target"))
    else:
        if rule.value is None:
            out.append(_err("CONFIG_INCOMPLETE", f"{rule.code}: no value configured", penalty_type_id=rule.penalty_type_id,
                            task_id=rule.task_id))
        elif rule.value <= 0:
            out.append(_err("VALUE_OUT_OF_RANGE", f"{rule.code}: value must be positive"))
        elif rule.effect == "PERCENT_REDUCTION" and rule.value > 100:
            out.append(_err("VALUE_OUT_OF_RANGE", f"{rule.code}: percentage must be at most 100"))
        if rule.effect == "PERCENT_REDUCTION" and profile is not None and (err := percent_ready(profile)):
            out.append(_err("CONFIG_INCOMPLETE", f"{rule.code}: {err}"))
    if rule.max_count is not None and rule.max_count < 1:
        out.append(_err("VALIDATION_FAILED", f"{rule.code}: max_count must be at least 1"))
    return out
