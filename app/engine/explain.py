"""JSON view of an Evaluation: every figure with its unit, plus the step trace."""
from __future__ import annotations

from app.engine.types import Evaluation, TaskSpec


def _s(v):
    from app.services.common import dec_out

    return dec_out(v)


def task_dict(to, t: TaskSpec) -> dict:
    return {
        "task_id": to.task_id, "code": to.code, "name": t.name, "unit": to.unit, "better": t.better,
        "ranking": to.ranking, "outcome": to.outcome, "chosen_version_id": to.chosen_version_id,
        "raw": to.raw_grade if to.raw_grade is not None else (_s(to.raw.value) if to.raw else None),
        "time_penalty_seconds": _s(to.time_penalty_seconds), "points_deduction": _s(to.points_deduction),
        "percent_reduction": _s(to.percent_reduction),
        "adjusted": to.raw_grade if to.raw_grade is not None else (_s(to.adjusted.value) if to.adjusted else None),
        "points_value": _s(to.points_value),
    }


def evaluation_dict(ev: Evaluation, tasks: dict[int, TaskSpec]) -> dict:
    return {
        "enrollment_id": ev.enrollment_id, "category_id": ev.category_id, "outcome": ev.outcome,
        "result_unit": ev.result_unit, "result_better": ev.result_better, "raw_total": _s(ev.raw_total),
        "time_penalty_seconds": _s(ev.time_penalty_seconds), "points_deduction": _s(ev.points_deduction),
        "percent_reduction": _s(ev.percent_reduction), "final": _s(ev.final), "flags": ev.flags,
        "tasks": [task_dict(ev.tasks[t], tasks[t]) for t in sorted(ev.tasks, key=lambda i: tasks[i].code)
                  if t in tasks],
        "trace": ev.trace,
    }
