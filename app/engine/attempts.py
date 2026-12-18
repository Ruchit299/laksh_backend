"""Attempt selection: BEST (by the task's better direction) or LAST. AVERAGE waits for decision D10."""
from __future__ import annotations

from app.engine.types import AttemptValue, TaskSpec
from app.engine.units import NotConfigured


def sort_value(a: AttemptValue, task: TaskSpec):
    if task.measure == "GRADE":
        return task.grades.get(a.value_grade or "", None)
    return a.value_num


def pick(ok: list[AttemptValue], task: TaskSpec) -> AttemptValue:
    if not ok:
        raise ValueError("no OK attempts")
    if task.attempt_policy == "LAST":
        return max(ok, key=lambda a: a.attempt_no)
    if task.attempt_policy == "AVERAGE":
        raise NotConfigured("AVERAGE_NOT_CONFIGURED",
                            f"Task {task.code}: AVERAGE attempts need a rounding decision (D10)", {"task_id": task.id})
    vals = [(sort_value(a, task), a.attempt_no, a) for a in ok]
    if any(v is None for v, _, _ in vals):
        bad = next(a for v, _, a in vals if v is None)
        raise NotConfigured("UNKNOWN_GRADE", f"Task {task.code}: grade {bad.value_grade!r} is not in the grade scale",
                            {"task_id": task.id})
    # best value; equal values -> earliest attempt (deterministic)
    if task.better == "LOWER":
        return min(vals, key=lambda t: (t[0], t[1]))[2]
    return min(vals, key=lambda t: (-t[0], t[1]))[2]
