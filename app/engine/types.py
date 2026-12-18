"""Frozen inputs and outputs of the pure engine (no database types)."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.engine.units import Quantity

MEASURE_UNIT = {"TIME": "SECONDS", "COUNT": "REPS", "DISTANCE": "METRES", "GRADE": "GRADE", "POINTS": "POINTS"}
EFFECT_VALUE_UNIT = {"ADD_TIME": "SECONDS", "SUBTRACT_POINTS": "POINTS", "PERCENT_REDUCTION": "PERCENT",
                     "DISQUALIFY": "NONE"}


@dataclass(frozen=True)
class TaskSpec:
    id: int
    code: str
    name: str
    measure: str
    unit: str
    better: str
    attempt_policy: str = "BEST"
    counts_toward_rank: bool = False
    grades: dict[str, int] = field(default_factory=dict)  # grade -> ordinal
    grade_points: dict[str, Decimal | None] = field(default_factory=dict)


@dataclass(frozen=True)
class ProfileSpec:
    result_unit: str
    result_better: str
    aggregate: str
    ranking_task_ids: tuple[int, ...]
    expression: str | None = None
    conversions: dict[str, Any] | None = None  # keys are task ids as strings
    tiebreak: tuple[dict, ...] = ()
    incomplete_policy: str = "HOLD"
    fixed_value: Decimal | None = None
    percent_base: str | None = None
    percent_combine: str | None = None
    points_floor_zero: bool | None = None
    rounding: dict | None = None
    version: int = 0


@dataclass(frozen=True)
class RuleSpec:
    penalty_type_id: int
    code: str
    effect: str
    value_unit: str
    target: str  # TASK | ROUND_TOTAL
    task_id: int | None
    value: Decimal | None
    max_count: int | None = None
    dq_scope: str | None = None


@dataclass(frozen=True)
class AttemptValue:
    version_id: int | None
    attempt_no: int
    status: str
    value_num: Decimal | None = None
    value_grade: str | None = None


@dataclass(frozen=True)
class PenaltyInput:
    event_id: int | None
    revision_id: int | None
    penalty_type_id: int
    task_id: int | None
    count: int
    value_override: Decimal | None = None


@dataclass
class ParticipantInput:
    enrollment_id: int
    category_id: int
    eligible: bool = True
    attempts: dict[int, list[AttemptValue]] = field(default_factory=dict)
    penalties: list[PenaltyInput] = field(default_factory=list)


@dataclass
class TaskOutcome:
    task_id: int
    code: str
    unit: str
    outcome: str  # OK | INCOMPLETE | DQ
    chosen_version_id: int | None = None
    raw: Quantity | None = None
    raw_grade: str | None = None
    time_penalty_seconds: Decimal | None = None
    points_deduction: Decimal | None = None
    percent_reduction: Decimal | None = None
    adjusted: Quantity | None = None
    points_value: Decimal | None = None
    ranking: bool = False


@dataclass
class Evaluation:
    enrollment_id: int
    category_id: int
    outcome: str  # RANKED | INCOMPLETE | DISQUALIFIED | NOT_ELIGIBLE
    result_unit: str
    result_better: str
    raw_total: Decimal | None = None
    time_penalty_seconds: Decimal | None = None
    points_deduction: Decimal | None = None
    percent_reduction: Decimal | None = None
    final: Decimal | None = None
    flags: dict = field(default_factory=dict)
    tasks: dict[int, TaskOutcome] = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)
    version_ids: list[int] = field(default_factory=list)
    penalty_revision_ids: list[int] = field(default_factory=list)


@dataclass
class RankRow:
    enrollment_id: int
    rank_no: int
    tie_group: int | None
    trace: list
    provisional: str = "OUT"
