"""Typed penalty application (blueprint Rev 2 §7 F11 compatibility matrix).

ADD_TIME          SECONDS  -> only on lower-is-better SECONDS measures (TIME tasks, SECONDS round total)
SUBTRACT_POINTS   POINTS   -> only on higher-is-better POINTS measures
PERCENT_REDUCTION PERCENT  -> only on higher-is-better POINTS measures; needs percent_base, percent_combine and
                              rounding from the profile (decision D10), otherwise NotConfigured
DISQUALIFY        NONE     -> outcome, never a number (handled by evaluate)
No value is ever defaulted: a rule without a value raises NotConfigured.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal

from app.engine.types import PenaltyInput, ProfileSpec, RuleSpec, TaskSpec
from app.engine.units import NotConfigured, Quantity, Unit

ROUNDING_MODES = {"HALF_UP": ROUND_HALF_UP, "HALF_EVEN": ROUND_HALF_EVEN, "DOWN": ROUND_DOWN, "UP": ROUND_UP,
                  "FLOOR": ROUND_FLOOR, "CEILING": ROUND_CEILING}
EFFECTS = ("ADD_TIME", "SUBTRACT_POINTS", "PERCENT_REDUCTION", "DISQUALIFY")


def measure_compat(effect: str, unit: str, better: str) -> str | None:
    """None when the effect may apply to a measure with this unit/direction, else the reason."""
    if effect == "DISQUALIFY":
        return None
    if effect == "ADD_TIME":
        if unit == "SECONDS" and better == "LOWER":
            return None
        return "ADD_TIME applies only to lower-is-better time (SECONDS) measures"
    if effect in ("SUBTRACT_POINTS", "PERCENT_REDUCTION"):
        if unit == "POINTS" and better == "HIGHER":
            return None
        return f"{effect} applies only to higher-is-better POINTS measures"
    return f"unknown effect {effect}"


def rule_compat(rule: RuleSpec, task: TaskSpec | None, profile: ProfileSpec | None) -> str | None:
    if rule.target == "TASK":
        if task is None:
            return "task rule needs a task of this round"
        return measure_compat(rule.effect, task.unit, task.better)
    if rule.target == "ROUND_TOTAL":
        if rule.effect == "DISQUALIFY":
            return None
        if profile is None:
            return "a scoring profile is needed before round-total penalties"
        return measure_compat(rule.effect, profile.result_unit, profile.result_better)
    return "target must be TASK or ROUND_TOTAL"


def round_dec(v: Decimal, rounding: dict | None) -> Decimal:
    if not rounding:
        raise NotConfigured("ROUNDING_NOT_CONFIGURED", "Rounding mode and precision are not decided (D10)")
    mode = ROUNDING_MODES.get(str(rounding.get("mode")))
    places = rounding.get("places")
    if mode is None or not isinstance(places, int) or not 0 <= places <= 3:
        raise NotConfigured("ROUNDING_NOT_CONFIGURED", "Rounding needs mode and places 0-3 (D10)")
    return v.quantize(Decimal(1).scaleb(-places), rounding=mode)


def percent_ready(profile: ProfileSpec) -> str | None:
    if profile.percent_base not in ("RAW", "AFTER_ABSOLUTE") or profile.percent_combine not in ("ADDITIVE", "COMPOUND"):
        return "PERCENT_REDUCTION needs percent base and combination decided (D10)"
    if not profile.rounding:
        return "PERCENT_REDUCTION needs a rounding mode and precision (D10)"
    return None


@dataclass
class Breakdown:
    time_penalty_seconds: Decimal | None = None
    points_deduction: Decimal | None = None
    percent_reduction: Decimal | None = None  # amount in POINTS removed by percentage penalties
    trace: list = field(default_factory=list)


def _value(rule: RuleSpec, ev: PenaltyInput) -> Decimal:
    v = ev.value_override if ev.value_override is not None else rule.value
    if v is None:
        raise NotConfigured("PENALTY_VALUE_MISSING", f"Penalty {rule.code} has no configured value",
                            {"penalty_type_id": rule.penalty_type_id, "task_id": rule.task_id})
    return Decimal(v)


def apply_penalties(q: Quantity, better: str, items: list[tuple[RuleSpec, PenaltyInput]], profile: ProfileSpec,
                    where: str) -> tuple[Quantity, Breakdown]:
    """Apply confirmed non-DQ penalties to one measure. Absolute penalties first, then percentages."""
    b = Breakdown()
    raw = q
    for rule, ev in items:
        if rule.effect == "DISQUALIFY":
            continue
        err = measure_compat(rule.effect, q.unit.value, better)
        if err:
            raise NotConfigured("INCOMPATIBLE_PENALTY_UNIT", f"{rule.code} on {where}: {err}")
    for rule, ev in items:
        if rule.effect == "ADD_TIME":
            amt = _value(rule, ev) * ev.count
            q = q + Quantity(amt, Unit.SECONDS)
            b.time_penalty_seconds = (b.time_penalty_seconds or Decimal(0)) + amt
            b.trace.append({"step": "penalty", "where": where, "code": rule.code, "effect": rule.effect,
                            "count": ev.count, "amount": str(amt), "unit": "SECONDS"})
        elif rule.effect == "SUBTRACT_POINTS":
            amt = _value(rule, ev) * ev.count
            q = q - Quantity(amt, Unit.POINTS)
            b.points_deduction = (b.points_deduction or Decimal(0)) + amt
            b.trace.append({"step": "penalty", "where": where, "code": rule.code, "effect": rule.effect,
                            "count": ev.count, "amount": str(amt), "unit": "POINTS"})
    pct = [(r, e) for r, e in items if r.effect == "PERCENT_REDUCTION"]
    if pct:
        if err := percent_ready(profile):
            raise NotConfigured("PERCENT_NOT_CONFIGURED", err)
        base = raw if profile.percent_base == "RAW" else q
        if profile.percent_combine == "ADDITIVE":
            total_pct = sum((_value(r, e) * e.count for r, e in pct), Decimal(0))
            total_pct = min(total_pct, Decimal(100))
            reduction = base.value * total_pct / Decimal(100)
        else:
            factor = Decimal(1)
            for r, e in pct:
                factor *= (Decimal(1) - _value(r, e) / Decimal(100)) ** e.count
            reduction = base.value * (Decimal(1) - factor)
        reduction = round_dec(reduction, profile.rounding)
        q = q - Quantity(reduction, Unit.POINTS)
        b.percent_reduction = reduction
        b.trace.append({"step": "percent", "where": where, "base": profile.percent_base,
                        "combine": profile.percent_combine, "amount": str(reduction), "unit": "POINTS",
                        "items": [{"code": r.code, "percent": str(_value(r, e)), "count": e.count} for r, e in pct]})
    if q.unit == Unit.POINTS and q.value < 0 and (b.points_deduction is not None or b.percent_reduction is not None):
        if profile.points_floor_zero is None:
            raise NotConfigured("POINTS_FLOOR_NOT_CONFIGURED",
                                f"Deductions make {where} negative and the floor-at-zero rule is not decided (D10)")
        if profile.points_floor_zero:
            b.trace.append({"step": "floor_zero", "where": where, "from": str(q.value)})
            q = Quantity(Decimal(0), Unit.POINTS)
    return q, b
