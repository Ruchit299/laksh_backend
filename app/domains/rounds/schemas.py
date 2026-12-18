from __future__ import annotations

from decimal import Decimal

from pydantic import Field
from app.core.schemas import TrimmedModel

MEASURE_UNIT = {"TIME": "SECONDS", "COUNT": "REPS", "DISTANCE": "METRES", "GRADE": "GRADE", "POINTS": "POINTS"}


class RoundIn(TrimmedModel):
    seq: int = Field(ge=1, le=50)
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str = Field(min_length=2, max_length=120)
    kind: str = Field(pattern="^(BATTERY|ELIMINATION|FINAL|CUSTOM)$")


class RoundPatch(TrimmedModel):
    seq: int | None = Field(default=None, ge=1, le=50)
    code: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str | None = Field(default=None, min_length=2, max_length=120)
    kind: str | None = Field(default=None, pattern="^(BATTERY|ELIMINATION|FINAL|CUSTOM)$")
    row_version: int | None = None
    reason: str | None = Field(default=None, max_length=500)


class TaskIn(TrimmedModel):
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str = Field(min_length=1, max_length=120)
    measure: str = Field(pattern="^(TIME|COUNT|DISTANCE|GRADE|POINTS)$")
    unit: str = Field(pattern="^(SECONDS|REPS|METRES|GRADE|POINTS)$")
    better: str = Field(pattern="^(LOWER|HIGHER)$")
    max_attempts: int = Field(default=1, ge=1, le=10)
    attempt_policy: str = Field(default="BEST", pattern="^(BEST|LAST|AVERAGE)$")
    min_valid: Decimal | None = None
    max_valid: Decimal | None = None
    decimals: int = Field(default=2, ge=0, le=3)
    counts_toward_rank: bool = False
    sort_order: int = 0
    reason: str | None = Field(default=None, max_length=500)


class TaskPatch(TrimmedModel):
    code: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    measure: str | None = Field(default=None, pattern="^(TIME|COUNT|DISTANCE|GRADE|POINTS)$")
    unit: str | None = Field(default=None, pattern="^(SECONDS|REPS|METRES|GRADE|POINTS)$")
    better: str | None = Field(default=None, pattern="^(LOWER|HIGHER)$")
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    attempt_policy: str | None = Field(default=None, pattern="^(BEST|LAST|AVERAGE)$")
    min_valid: Decimal | None = None
    max_valid: Decimal | None = None
    clear_valid_range: bool = False
    decimals: int | None = Field(default=None, ge=0, le=3)
    counts_toward_rank: bool | None = None
    sort_order: int | None = None
    row_version: int | None = None
    reason: str | None = Field(default=None, max_length=500)


class GradeIn(TrimmedModel):
    grade: str = Field(min_length=1, max_length=8)
    ordinal: int = Field(ge=1, le=100)
    points: Decimal | None = None


class GradesIn(TrimmedModel):
    grades: list[GradeIn]
    reason: str | None = Field(default=None, max_length=500)


class CategoryRuleIn(TrimmedModel):
    category_id: int
    min_valid: Decimal | None = None
    max_valid: Decimal | None = None
    min_standard: Decimal | None = None
    max_standard: Decimal | None = None


class CategoryRulesIn(TrimmedModel):
    rules: list[CategoryRuleIn]
    reason: str | None = Field(default=None, max_length=500)


class ReasonIn(TrimmedModel):
    reason: str | None = Field(default=None, max_length=500)
