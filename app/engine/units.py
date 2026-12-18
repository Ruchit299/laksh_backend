"""Typed quantities. Seconds never add to points: mixing units raises UnitError."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class Unit(str, Enum):
    SECONDS = "SECONDS"
    REPS = "REPS"
    METRES = "METRES"
    GRADE = "GRADE"
    POINTS = "POINTS"
    NUMBER = "NUMBER"
    PERCENT = "PERCENT"


class UnitError(Exception):
    """Arithmetic between incompatible units (maps to EXPRESSION_TYPE_ERROR / INCOMPATIBLE_PENALTY_UNIT)."""


class NotConfigured(Exception):
    """A feature needs a business decision / configuration that is not present (maps to CONFIG_INCOMPLETE)."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


def D(v) -> Decimal:
    if isinstance(v, Decimal):
        return v
    if isinstance(v, float):
        return Decimal(str(v))
    return Decimal(v)


@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: Unit

    def __post_init__(self):
        object.__setattr__(self, "value", D(self.value))
        object.__setattr__(self, "unit", Unit(self.unit))

    def _same(self, other: Quantity, op: str) -> None:
        if not isinstance(other, Quantity):
            raise UnitError(f"cannot {op} {self.unit.value} and a plain number")
        if other.unit != self.unit:
            raise UnitError(f"cannot {op} {self.unit.value} and {other.unit.value}")

    def __add__(self, other: Quantity) -> Quantity:
        self._same(other, "add")
        if self.unit == Unit.GRADE:
            raise UnitError("grades are ordinal and cannot be added")
        return Quantity(self.value + other.value, self.unit)

    def __sub__(self, other: Quantity) -> Quantity:
        self._same(other, "subtract")
        if self.unit == Unit.GRADE:
            raise UnitError("grades are ordinal and cannot be subtracted")
        return Quantity(self.value - other.value, self.unit)

    def __mul__(self, other: Quantity) -> Quantity:
        if not isinstance(other, Quantity):
            raise UnitError("multiply by a NUMBER quantity")
        if other.unit == Unit.NUMBER and self.unit != Unit.GRADE:
            return Quantity(self.value * other.value, self.unit)
        if self.unit == Unit.NUMBER and other.unit != Unit.GRADE:
            return Quantity(self.value * other.value, other.unit)
        raise UnitError(f"cannot multiply {self.unit.value} by {other.unit.value}")

    def __truediv__(self, other: Quantity) -> Quantity:
        if not isinstance(other, Quantity):
            raise UnitError("divide by a NUMBER quantity")
        if other.value == 0:
            raise UnitError("division by zero")
        if self.unit == Unit.GRADE or other.unit == Unit.GRADE:
            raise UnitError("grades are ordinal and cannot be divided")
        if other.unit == Unit.NUMBER:
            return Quantity(self.value / other.value, self.unit)
        if other.unit == self.unit:
            return Quantity(self.value / other.value, Unit.NUMBER)
        raise UnitError(f"cannot divide {self.unit.value} by {other.unit.value}")

    def __neg__(self) -> Quantity:
        if self.unit == Unit.GRADE:
            raise UnitError("grades cannot be negated")
        return Quantity(-self.value, self.unit)

    def as_dict(self) -> dict:
        from app.services.common import dec_out

        return {"value": dec_out(self.value), "unit": self.unit.value}


def num(v) -> Quantity:
    return Quantity(D(v), Unit.NUMBER)


def better_of(a: Decimal, b: Decimal, better: str) -> bool:
    """True when a is strictly better than b."""
    return a < b if better == "LOWER" else a > b
