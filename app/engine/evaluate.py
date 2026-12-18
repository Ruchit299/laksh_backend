"""evaluate(): one participant's typed round result (pure). Mirrors blueprint Rev 2 §7 F11 pseudo-code.

* Penalties apply at the measure they are declared on, before conversion; totals stay per unit.
* Missing ranking task -> INCOMPLETE (HOLD). EXCLUDE / FIXED_VALUE need decision D5 -> NotConfigured.
* DISQUALIFY -> task DQ or participant DISQUALIFIED, flagged held_for_coach (decision D11).
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.aggregate import aggregate, conversion_for, to_points
from app.engine.attempts import pick
from app.engine.penalties import Breakdown, apply_penalties
from app.engine.types import Evaluation, ParticipantInput, PenaltyInput, ProfileSpec, RuleSpec, TaskOutcome, TaskSpec
from app.engine.units import NotConfigured, Quantity, Unit, UnitError


def _s(v) -> str | None:
    from app.services.common import dec_out

    return dec_out(v)


def index_rules(rules: list[RuleSpec]) -> dict[tuple[int, int | None], RuleSpec]:
    idx: dict[tuple[int, int | None], RuleSpec] = {}
    for r in rules:
        idx[(r.penalty_type_id, r.task_id if r.target == "TASK" else None)] = r
    return idx


def lookup_rule(idx: dict, pen: PenaltyInput) -> RuleSpec:
    """Task rule takes precedence over a round-total rule of the same penalty type."""
    rule = None
    if pen.task_id is not None:
        rule = idx.get((pen.penalty_type_id, pen.task_id))
    if rule is None:
        rule = idx.get((pen.penalty_type_id, None))
    if rule is None:
        raise NotConfigured("PENALTY_RULE_MISSING", "A confirmed penalty has no rule in the current rule version",
                            {"penalty_type_id": pen.penalty_type_id, "task_id": pen.task_id, "event_id": pen.event_id})
    return rule


def _add(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    if a is None and b is None:
        return None
    return (a or Decimal(0)) + (b or Decimal(0))


def evaluate(p: ParticipantInput, profile: ProfileSpec, tasks: dict[int, TaskSpec], rules: list[RuleSpec]
             ) -> Evaluation:
    ev = Evaluation(p.enrollment_id, p.category_id, "RANKED", profile.result_unit, profile.result_better)
    ranking = set(profile.ranking_task_ids)
    idx = index_rules(rules)

    task_items: dict[int, list[tuple[RuleSpec, PenaltyInput]]] = {}
    round_items: list[tuple[RuleSpec, PenaltyInput]] = []
    dq_items: list[tuple[RuleSpec, PenaltyInput]] = []
    for pen in p.penalties:
        rule = lookup_rule(idx, pen)
        if pen.revision_id is not None:
            ev.penalty_revision_ids.append(pen.revision_id)
        if rule.effect == "DISQUALIFY":
            dq_items.append((rule, pen))
        elif rule.target == "TASK":
            task_items.setdefault(rule.task_id, []).append((rule, pen))
        else:
            round_items.append((rule, pen))

    incomplete: list[str] = []
    dq_tasks: list[str] = []
    for tid in sorted(tasks):
        t = tasks[tid]
        is_rank = tid in ranking
        attempts = p.attempts.get(tid, [])
        ok = [a for a in attempts if a.status == "OK"]
        to = TaskOutcome(task_id=tid, code=t.code, unit=t.unit, outcome="OK", ranking=is_rank)
        ev.tasks[tid] = to
        if not ok:
            to.outcome = "DQ" if any(a.status == "DQ" for a in attempts) else "INCOMPLETE"
            if is_rank:
                (dq_tasks if to.outcome == "DQ" else incomplete).append(t.code)
            continue
        try:
            chosen = pick(ok, t)
        except NotConfigured as e:
            if is_rank:
                raise
            ev.flags.setdefault("warnings", []).append(e.message)
            to.outcome = "INCOMPLETE"
            continue
        to.chosen_version_id = chosen.version_id
        if chosen.version_id is not None and is_rank:
            ev.version_ids.append(chosen.version_id)
        if t.measure == "GRADE":
            raw = Quantity(Decimal(t.grades[chosen.value_grade]), Unit.GRADE)
            to.raw_grade = chosen.value_grade
        else:
            raw = Quantity(chosen.value_num, Unit(t.unit))
        to.raw = raw
        items = task_items.get(tid, [])
        try:
            adjusted, bd = apply_penalties(raw, t.better, items, profile, t.code) if items else (raw, Breakdown())
        except NotConfigured:
            if is_rank:
                raise
            adjusted, bd = raw, Breakdown()
            ev.flags.setdefault("warnings", []).append(f"penalties on {t.code} not applied (not configured)")
        to.adjusted = adjusted
        to.time_penalty_seconds, to.points_deduction, to.percent_reduction = (
            bd.time_penalty_seconds, bd.points_deduction, bd.percent_reduction)
        ev.trace.append({"step": "attempt", "task": t.code, "attempt_no": chosen.attempt_no,
                         "value": chosen.value_grade if t.measure == "GRADE" else _s(raw.value), "unit": t.unit})
        ev.trace.extend(bd.trace)
        if items:
            ev.trace.append({"step": "task_adjusted", "task": t.code, "value": _s(adjusted.value), "unit": t.unit})
        if profile.aggregate == "WEIGHTED_POINTS" and is_rank:
            try:
                to.points_value = to_points(t, adjusted, to.raw_grade, conversion_for(profile, tid)).value
            except (NotConfigured, UnitError):
                pass  # reported by aggregate below

    for rule, pen in dq_items:
        scope = rule.dq_scope or ("TASK" if rule.target == "TASK" else "ROUND")
        ev.trace.append({"step": "disqualify", "code": rule.code, "scope": scope,
                         "task": tasks[rule.task_id].code if rule.task_id in tasks else None})
        if scope == "TASK" and rule.task_id in ev.tasks:
            ev.tasks[rule.task_id].outcome = "DQ"
            if rule.task_id in ranking and tasks[rule.task_id].code not in dq_tasks:
                dq_tasks.append(tasks[rule.task_id].code)
        else:
            ev.flags["round_dq"] = True

    if not p.eligible:
        ev.outcome = "NOT_ELIGIBLE"
        return ev
    if ev.flags.get("round_dq") or dq_tasks:
        ev.outcome = "DISQUALIFIED"
        ev.flags.update({"dq_tasks": dq_tasks, "held_for_coach": True})
        return ev
    if incomplete:
        if profile.incomplete_policy != "HOLD":
            raise NotConfigured("INCOMPLETE_POLICY_NOT_DECIDED",
                                f"Incomplete policy {profile.incomplete_policy} is unavailable until decision D5")
        ev.outcome = "INCOMPLETE"
        ev.flags.update({"incomplete_tasks": incomplete, "held_for_coach": True})
        return ev

    try:
        raw_vals = {tid: (ev.tasks[tid].raw, ev.tasks[tid].raw_grade) for tid in profile.ranking_task_ids}
        adj_vals = {tid: (ev.tasks[tid].adjusted, ev.tasks[tid].raw_grade) for tid in profile.ranking_task_ids}
        raw_total, _ = aggregate(profile, tasks, raw_vals)
        total, pts = aggregate(profile, tasks, adj_vals)
    except UnitError as e:
        raise NotConfigured("UNIT_ERROR", str(e)) from None
    for tid, v in pts.items():
        ev.tasks[tid].points_value = v
    ev.raw_total = raw_total.value
    ev.trace.append({"step": "aggregate", "method": profile.aggregate, "raw_total": _s(raw_total.value),
                     "total": _s(total.value), "unit": profile.result_unit})
    final, bd = (apply_penalties(total, profile.result_better, round_items, profile, "round total")
                 if round_items else (total, Breakdown()))
    ev.trace.extend(bd.trace)

    ranking_outcomes = [ev.tasks[t] for t in profile.ranking_task_ids]
    if profile.result_unit == "SECONDS":
        tp = None
        for to in ranking_outcomes:
            tp = _add(tp, to.time_penalty_seconds)
        ev.time_penalty_seconds = _add(tp, bd.time_penalty_seconds)
    else:
        pd = pr = None
        for to in ranking_outcomes:  # task-level deductions on POINTS tasks (before any weighting)
            if to.unit == "POINTS":
                pd = _add(pd, to.points_deduction)
                pr = _add(pr, to.percent_reduction)
        ev.points_deduction = _add(pd, bd.points_deduction)
        ev.percent_reduction = _add(pr, bd.percent_reduction)
    ev.final = final.value
    ev.trace.append({"step": "final", "value": _s(final.value), "unit": profile.result_unit,
                     "better": profile.result_better})
    return ev
