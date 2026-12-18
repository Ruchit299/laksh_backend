"""Pure engine tests: units, penalties, attempts, aggregates, expressions, ranking, golden sheets, properties."""
from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.engine import expression
from app.engine.evaluate import evaluate
from app.engine.penalties import apply_penalties, measure_compat
from app.engine.rank import provisional, rank_category
from app.engine.types import AttemptValue, ParticipantInput, PenaltyInput, ProfileSpec, RuleSpec, TaskSpec
from app.engine.units import NotConfigured, Quantity, Unit, UnitError
from app.engine.validate import decision_issues, rule_issues, validate_profile
from tests.scoring.golden_rows import ROWS

T = {
    1: TaskSpec(1, "M60", "60 Mt", "TIME", "SECONDS", "LOWER", counts_toward_rank=True),
    2: TaskSpec(2, "SR", "Shuttle", "TIME", "SECONDS", "LOWER", counts_toward_rank=True),
    3: TaskSpec(3, "VD", "V Drill", "TIME", "SECONDS", "LOWER", counts_toward_rank=True),
    4: TaskSpec(4, "SITUP", "Situp", "COUNT", "REPS", "HIGHER"),
    5: TaskSpec(5, "COORD", "Coord", "GRADE", "GRADE", "HIGHER", grades={"E": 1, "G": 2, "S": 3},
                grade_points={"E": None, "G": None, "S": None}),
}
SUM = ProfileSpec("SECONDS", "LOWER", "SUM", (1, 2, 3))
D = Decimal


def person(eid, m60, sr, vd, cat=1, penalties=(), extra=None):
    p = ParticipantInput(eid, cat)
    for tid, v in ((1, m60), (2, sr), (3, vd)):
        if v is not None:
            p.attempts[tid] = [AttemptValue(eid * 10 + tid, 1, "OK", D(v))]
    for tid, avs in (extra or {}).items():
        p.attempts[tid] = avs
    p.penalties = list(penalties)
    return p


# ---------------------------------------------------------------------------------- units
def test_units_refuse_mixing():
    s = Quantity(D("1.5"), Unit.SECONDS)
    with pytest.raises(UnitError):
        _ = s + Quantity(D(1), Unit.POINTS)
    assert (s + s).value == D("3.0")
    assert (s * Quantity(D(2), Unit.NUMBER)).unit == Unit.SECONDS
    assert (s / s).unit == Unit.NUMBER
    with pytest.raises(UnitError):
        _ = Quantity(D(1), Unit.GRADE) + Quantity(D(1), Unit.GRADE)


@given(st.decimals(min_value=0, max_value=1000, places=3), st.decimals(min_value=0, max_value=1000, places=3))
def test_property_seconds_plus_points_always_errors(a, b):
    with pytest.raises(UnitError):
        _ = Quantity(a, Unit.SECONDS) + Quantity(b, Unit.POINTS)


# ------------------------------------------------------------------------------- golden
@pytest.mark.parametrize("row", [r for r in ROWS if r[6] is None], ids=lambda r: f"{r[0]}{r[1]}")
def test_golden_sum_matches_sheet(row):
    sheet, sr_no, m60, sr, vd, total, _ = row
    ev = evaluate(person(1, m60, sr, vd), SUM, T, [])
    assert ev.outcome == "RANKED"
    assert ev.final == D(total) and ev.raw_total == D(total)
    assert ev.time_penalty_seconds is None


def test_golden_flagged_rows_are_documented():
    flagged = [r for r in ROWS if r[6]]
    assert len(ROWS) - len(flagged) >= 50
    for sheet, sr_no, m60, sr, vd, total, _ in flagged:
        assert D(m60) + D(sr) + D(vd) != D(total)  # the sheet's printed figure is the anomaly, not the engine


def test_blueprint_illustration_with_configured_values():
    """Kadi row 3 with a coach-configured 0.5 s per occurrence (test value only, not a default)."""
    miss = RuleSpec(10, "MISS_TOUCH", "ADD_TIME", "SECONDS", "TASK", 2, D("0.5"))
    side = RuleSpec(11, "SIDEWAYS", "ADD_TIME", "SECONDS", "TASK", 2, D("0.5"))
    p = person(1, "7.75", "13.10", "13.44", penalties=[PenaltyInput(1, 1, 10, 2, 1), PenaltyInput(2, 2, 11, 2, 1)])
    ev = evaluate(p, SUM, T, [miss, side])
    assert ev.raw_total == D("34.29") and ev.time_penalty_seconds == D("1.0") and ev.final == D("35.29")


# ----------------------------------------------------------------------------- penalties
def test_compatibility_matrix():
    assert measure_compat("ADD_TIME", "SECONDS", "LOWER") is None
    assert measure_compat("ADD_TIME", "SECONDS", "HIGHER")
    assert measure_compat("ADD_TIME", "POINTS", "HIGHER")
    assert measure_compat("SUBTRACT_POINTS", "POINTS", "HIGHER") is None
    assert measure_compat("SUBTRACT_POINTS", "SECONDS", "LOWER")
    assert measure_compat("PERCENT_REDUCTION", "REPS", "HIGHER")
    assert measure_compat("DISQUALIFY", "GRADE", "HIGHER") is None


def test_rule_issues():
    sit = T[4]
    bad = RuleSpec(1, "X", "ADD_TIME", "SECONDS", "TASK", 4, D(1))
    assert rule_issues(bad, sit, SUM)[0]["code"] == "INCOMPATIBLE_PENALTY_UNIT"
    novalue = RuleSpec(1, "X", "ADD_TIME", "SECONDS", "TASK", 1, None)
    assert rule_issues(novalue, T[1], SUM)[0]["code"] == "CONFIG_INCOMPLETE"
    dq = RuleSpec(1, "DQ", "DISQUALIFY", "NONE", "TASK", 1, None, dq_scope=None)
    assert any(i["code"] == "CONFIG_INCOMPLETE" for i in rule_issues(dq, T[1], SUM))
    pts = ProfileSpec("POINTS", "HIGHER", "WEIGHTED_POINTS", (1,))
    pct = RuleSpec(1, "P", "PERCENT_REDUCTION", "PERCENT", "ROUND_TOTAL", None, D(10))
    assert any("D10" in i["message"] for i in rule_issues(pct, None, pts))


def test_missing_penalty_value_is_not_defaulted():
    rule = RuleSpec(10, "MISS", "ADD_TIME", "SECONDS", "TASK", 2, None)
    with pytest.raises(NotConfigured) as e:
        evaluate(person(1, "7", "13", "13", penalties=[PenaltyInput(1, 1, 10, 2, 1)]), SUM, T, [rule])
    assert e.value.code == "PENALTY_VALUE_MISSING"


def test_confirmed_penalty_without_rule_is_config_error():
    with pytest.raises(NotConfigured) as e:
        evaluate(person(1, "7", "13", "13", penalties=[PenaltyInput(1, 1, 99, 2, 1)]), SUM, T, [])
    assert e.value.code == "PENALTY_RULE_MISSING"


def _pts_profile(**kw):
    base = dict(result_unit="POINTS", result_better="HIGHER", aggregate="WEIGHTED_POINTS", ranking_task_ids=(9,))
    base.update(kw)
    return ProfileSpec(**base)


PT_TASK = {9: TaskSpec(9, "SCORE", "Score", "POINTS", "POINTS", "HIGHER", counts_toward_rank=True)}


def _pts_person(v, pens=()):
    p = ParticipantInput(1, 1)
    p.attempts[9] = [AttemptValue(1, 1, "OK", D(v))]
    p.penalties = list(pens)
    return p


def test_subtract_points_and_floor_decision():
    rule = RuleSpec(1, "DED", "SUBTRACT_POINTS", "POINTS", "TASK", 9, D(5))
    ev = evaluate(_pts_person("12", [PenaltyInput(1, 1, 1, 9, 2)]), _pts_profile(), PT_TASK, [rule])
    assert ev.final == D(2) and ev.points_deduction == D(10)
    with pytest.raises(NotConfigured) as e:  # would go negative, floor rule undecided
        evaluate(_pts_person("8", [PenaltyInput(1, 1, 1, 9, 2)]), _pts_profile(), PT_TASK, [rule])
    assert e.value.code == "POINTS_FLOOR_NOT_CONFIGURED"
    ev = evaluate(_pts_person("8", [PenaltyInput(1, 1, 1, 9, 2)]), _pts_profile(points_floor_zero=True), PT_TASK, [rule])
    assert ev.final == 0


def test_percent_needs_decisions_then_applies():
    rule = RuleSpec(2, "PCT", "PERCENT_REDUCTION", "PERCENT", "ROUND_TOTAL", None, D(10))
    pen = [PenaltyInput(1, 1, 2, None, 2)]
    with pytest.raises(NotConfigured):
        evaluate(_pts_person("50", pen), _pts_profile(), PT_TASK, [rule])
    add = _pts_profile(percent_base="RAW", percent_combine="ADDITIVE", rounding={"mode": "HALF_UP", "places": 2})
    assert evaluate(_pts_person("50", pen), add, PT_TASK, [rule]).final == D("40.00")
    comp = _pts_profile(percent_base="RAW", percent_combine="COMPOUND", rounding={"mode": "HALF_UP", "places": 2})
    assert evaluate(_pts_person("50", pen), comp, PT_TASK, [rule]).final == D("40.50")


@settings(max_examples=60)
@given(st.decimals(min_value=1, max_value=99, places=2), st.decimals(min_value="0.01", max_value=5, places=2),
       st.integers(min_value=1, max_value=5))
def test_property_penalty_never_improves(raw, value, count):
    rule = RuleSpec(1, "T", "ADD_TIME", "SECONDS", "TASK", 1, value)
    q, _ = apply_penalties(Quantity(raw, Unit.SECONDS), "LOWER", [(rule, PenaltyInput(1, 1, 1, 1, count))], SUM, "x")
    assert q.value > raw  # lower is better -> strictly worse
    rule2 = RuleSpec(1, "P", "SUBTRACT_POINTS", "POINTS", "TASK", 9, value)
    q2, _ = apply_penalties(Quantity(raw, Unit.POINTS), "HIGHER", [(rule2, PenaltyInput(1, 1, 1, 9, count))],
                            _pts_profile(points_floor_zero=False), "x")
    assert q2.value < raw


# ------------------------------------------------------------------------- outcomes
def test_incomplete_hold_and_status_dq():
    ev = evaluate(person(1, "7", None, "13"), SUM, T, [])
    assert ev.outcome == "INCOMPLETE" and ev.flags["incomplete_tasks"] == ["SR"]
    foul = person(1, "7", None, "13", extra={2: [AttemptValue(5, 1, "FOUL")]})
    assert evaluate(foul, SUM, T, []).outcome == "INCOMPLETE"
    dq = person(1, "7", None, "13", extra={2: [AttemptValue(5, 1, "DQ")]})
    ev = evaluate(dq, SUM, T, [])
    assert ev.outcome == "DISQUALIFIED" and ev.flags["held_for_coach"]
    with pytest.raises(NotConfigured):
        evaluate(person(1, "7", None, "13"), ProfileSpec("SECONDS", "LOWER", "SUM", (1, 2, 3),
                                                         incomplete_policy="EXCLUDE"), T, [])


def test_disqualify_rule_and_not_eligible():
    rule = RuleSpec(5, "DQ", "DISQUALIFY", "NONE", "ROUND_TOTAL", None, None, dq_scope="ROUND")
    ev = evaluate(person(1, "7", "13", "13", penalties=[PenaltyInput(1, 1, 5, None, 1)]), SUM, T, [rule])
    assert ev.outcome == "DISQUALIFIED"
    p = person(1, "7", "13", "13")
    p.eligible = False
    assert evaluate(p, SUM, T, []).outcome == "NOT_ELIGIBLE"


def test_attempt_policies():
    t = TaskSpec(1, "M60", "60", "TIME", "SECONDS", "LOWER", counts_toward_rank=True)
    p = person(1, None, "13", "13", extra={1: [AttemptValue(1, 1, "OK", D("7.5")), AttemptValue(2, 2, "OK", D("7.2")),
                                               AttemptValue(3, 3, "FOUL")]})
    assert evaluate(p, SUM, {**T, 1: t}, []).tasks[1].raw.value == D("7.2")
    last = TaskSpec(1, "M60", "60", "TIME", "SECONDS", "LOWER", attempt_policy="LAST", counts_toward_rank=True)
    assert evaluate(p, SUM, {**T, 1: last}, []).tasks[1].raw.value == D("7.2")
    avg = TaskSpec(1, "M60", "60", "TIME", "SECONDS", "LOWER", attempt_policy="AVERAGE", counts_toward_rank=True)
    with pytest.raises(NotConfigured):
        evaluate(p, SUM, {**T, 1: avg}, [])


def test_grade_ordinal_without_points():
    p = person(1, "7", "13", "13", extra={5: [AttemptValue(9, 1, "OK", value_grade="S")]})
    ev = evaluate(p, SUM, T, [])
    assert ev.tasks[5].raw_grade == "S" and ev.outcome == "RANKED"
    w = ProfileSpec("POINTS", "HIGHER", "WEIGHTED_POINTS", (5,), conversions={"5": {"type": "grade_points"}})
    t5 = {5: TaskSpec(5, "COORD", "Coord", "GRADE", "GRADE", "HIGHER", counts_toward_rank=True,
                      grades={"E": 1, "G": 2, "S": 3}, grade_points={"E": None, "G": None, "S": None})}
    assert decision_issues(w, t5)
    with pytest.raises(NotConfigured):
        evaluate(ParticipantInput(1, 1, attempts={5: [AttemptValue(9, 1, "OK", value_grade="S")]}), w, t5, [])


# ------------------------------------------------------------------------- validation
def test_profile_validation():
    assert validate_profile(SUM, T) == []
    mixed = ProfileSpec("SECONDS", "LOWER", "SUM", (1, 4))
    assert any(e["code"] == "EXPRESSION_TYPE_ERROR" for e in validate_profile(mixed, {**T, 4: TaskSpec(
        4, "SITUP", "S", "COUNT", "REPS", "HIGHER", counts_toward_rank=True)}))
    expr_ok = ProfileSpec("SECONDS", "LOWER", "EXPRESSION", (1, 2, 3), expression="M60 + SR + 2 * VD")
    assert validate_profile(expr_ok, T) == []
    expr_bad = ProfileSpec("SECONDS", "LOWER", "EXPRESSION", (1, 2, 3), expression="M60 * SR")
    assert validate_profile(expr_bad, T)[0]["code"] == "EXPRESSION_TYPE_ERROR"
    assert validate_profile(ProfileSpec("SECONDS", "LOWER", "SUM", ()), T)


@pytest.mark.parametrize("src", ["__import__('os')", "M60.real", "[M60]", "M60 if 1 else 2", "lambda: 1",
                                 "open('x')", "M60 ** 2", "max(M60, key=1)"])
def test_expression_injection_rejected(src):
    with pytest.raises(expression.ExpressionError):
        expression.parse(src)


def test_expression_evaluates_typed():
    env = {"M60": Quantity(D("7.37"), Unit.SECONDS), "SR": Quantity(D("12.78"), Unit.SECONDS)}
    assert expression.evaluate("M60 + SR", env).value == D("20.15")
    assert expression.evaluate("max(M60, SR) - 0 * SR", env).value == D("12.78")
    with pytest.raises(UnitError):
        expression.evaluate("M60 + 1", env)


# ----------------------------------------------------------------------------- ranking
def _evals(finals):
    out = []
    for i, f in enumerate(finals, start=1):
        out.append(evaluate(person(i, f, "0", "0"), SUM, T, []))
    return out


def test_competition_ranking_and_ties():
    rows = rank_category(_evals(["30", "31", "31", "32"]), SUM, T)
    assert [r.rank_no for r in rows] == [1, 2, 2, 4]
    assert rows[1].tie_group == rows[2].tie_group == 1 and rows[0].tie_group is None
    prov = provisional(rows, 2)
    assert [r.provisional for r in prov] == ["IN", "TIE_AT_CUT", "TIE_AT_CUT", "OUT"]
    assert [r.provisional for r in provisional(rank_category(_evals(["30", "31", "31", "32"]), SUM, T), 3)] == \
        ["IN", "IN", "IN", "OUT"]
    assert all(r.provisional == "OUT" for r in provisional(rank_category(_evals(["30", "31"]), SUM, T), 0))


def test_configured_tiebreak_breaks_ties():
    a = evaluate(person(1, "7", "13", "10"), SUM, T, [])
    b = evaluate(person(2, "8", "12", "10"), SUM, T, [])
    tb = ProfileSpec("SECONDS", "LOWER", "SUM", (1, 2, 3), tiebreak=({"type": "task", "task_id": 1},))
    rows = rank_category([b, a], tb, T)
    assert [(r.enrollment_id, r.rank_no) for r in rows] == [(1, 1), (2, 2)]
    rows = rank_category([b, a], SUM, T)  # no configured order -> tie
    assert rows[0].rank_no == rows[1].rank_no == 1


@settings(max_examples=40)
@given(st.lists(st.decimals(min_value=20, max_value=40, places=2), min_size=2, max_size=12), st.randoms())
def test_property_input_order_does_not_change_ranks(finals, rnd):
    evals = _evals([str(f) for f in finals])
    base = {r.enrollment_id: r.rank_no for r in rank_category(evals, SUM, T)}
    shuffled = list(evals)
    rnd.shuffle(shuffled)
    assert {r.enrollment_id: r.rank_no for r in rank_category(shuffled, SUM, T)} == base
