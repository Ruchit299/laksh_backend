"""Aggregation of ranking-task measures into the round result (SUM / WEIGHTED_POINTS / EXPRESSION)."""
from __future__ import annotations

from decimal import Decimal

from app.engine import expression
from app.engine.types import ProfileSpec, TaskSpec
from app.engine.units import NotConfigured, Quantity, Unit, UnitError

CONVERSION_TYPES = ("grade_points", "table", "linear", "identity")


def conversion_for(profile: ProfileSpec, task_id: int) -> dict | None:
    conv = profile.conversions or {}
    return conv.get(str(task_id)) or conv.get(task_id)  # type: ignore[call-overload]


def to_points(task: TaskSpec, q: Quantity, grade: str | None, conv: dict | None) -> Quantity:
    """Configured conversion of one task measure into POINTS (no built-in tables)."""
    if conv is None:
        if q.unit == Unit.POINTS:
            return q
        raise NotConfigured("CONVERSION_MISSING", f"Task {task.code} needs a points conversion", {"task_id": task.id})
    kind = conv.get("type")
    if kind == "identity":
        if q.unit != Unit.POINTS:
            raise UnitError(f"Task {task.code} is {q.unit.value}, identity conversion needs POINTS")
        return q
    if kind == "grade_points":
        if task.measure != "GRADE":
            raise UnitError(f"grade_points conversion used on non-grade task {task.code}")
        pts = task.grade_points.get(grade or "")
        if pts is None:
            raise NotConfigured("GRADE_POINTS_MISSING", f"Grade {grade!r} of {task.code} has no points (D9)",
                                {"task_id": task.id})
        return Quantity(Decimal(pts), Unit.POINTS)
    if q.unit == Unit.GRADE:
        raise UnitError(f"Task {task.code} is an ordinal grade; use grade_points")
    if kind == "table":
        for row in conv.get("rows") or []:
            lo, hi, pts = row[0], row[1], row[2]
            if (lo is None or q.value >= Decimal(str(lo))) and (hi is None or q.value <= Decimal(str(hi))):
                return Quantity(Decimal(str(pts)), Unit.POINTS)
        raise NotConfigured("CONVERSION_NO_MATCH", f"{task.code} value {q.value} is outside the points table",
                            {"task_id": task.id})
    if kind == "linear":
        a, b = conv.get("a"), conv.get("b", 0)
        if a is None:
            raise NotConfigured("CONVERSION_MISSING", f"Linear conversion of {task.code} needs 'a'")
        return Quantity(Decimal(str(a)) * q.value + Decimal(str(b)), Unit.POINTS)
    raise NotConfigured("CONVERSION_MISSING", f"Unknown conversion type for {task.code}")


def weight_of(conv: dict | None) -> Decimal:
    if conv and conv.get("weight") is not None:
        return Decimal(str(conv["weight"]))
    return Decimal(1)


def aggregate(profile: ProfileSpec, tasks: dict[int, TaskSpec], values: dict[int, tuple[Quantity, str | None]]
              ) -> tuple[Quantity, dict[int, Decimal]]:
    """values: task_id -> (measure, grade). Returns (total, per-task points when converted)."""
    ru = Unit(profile.result_unit)
    points: dict[int, Decimal] = {}
    if profile.aggregate == "SUM":
        total = Quantity(Decimal(0), ru)
        for tid in profile.ranking_task_ids:
            q, _ = values[tid]
            if q.unit != ru:
                raise UnitError(f"SUM needs every ranking task in {ru.value}; {tasks[tid].code} is {q.unit.value}")
            total = total + q
        return total, points
    if profile.aggregate == "WEIGHTED_POINTS":
        if ru != Unit.POINTS:
            raise UnitError("WEIGHTED_POINTS needs result unit POINTS")
        total = Quantity(Decimal(0), Unit.POINTS)
        for tid in profile.ranking_task_ids:
            q, g = values[tid]
            conv = conversion_for(profile, tid)
            p = to_points(tasks[tid], q, g, conv)
            points[tid] = p.value
            total = total + p * Quantity(weight_of(conv), Unit.NUMBER)
        return total, points
    if profile.aggregate == "EXPRESSION":
        env = {tasks[tid].code: values[tid][0] for tid in profile.ranking_task_ids}
        out = expression.evaluate(profile.expression or "", env, profile.rounding)
        if out.unit != ru:
            raise UnitError(f"expression result is {out.unit.value}, expected {ru.value}")
        return out, points
    raise NotConfigured("AGGREGATE_UNKNOWN", f"Unknown aggregate {profile.aggregate}")
