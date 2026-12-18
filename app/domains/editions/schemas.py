from __future__ import annotations

from datetime import date

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from app.core.schemas import TrimmedModel


def _check_tz(v: str | None) -> str | None:
    if v is None:
        return v
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("Unknown timezone (use an IANA name such as Asia/Kolkata)") from None
    return v


class EditionIn(TrimmedModel):
    season_no: int = Field(ge=1, le=999)
    name: str = Field(min_length=2, max_length=120)
    year: int = Field(ge=2000, le=2100)
    starts_on: date | None = None
    ends_on: date | None = None
    timezone: str = Field(default="Asia/Kolkata", max_length=64)
    reg_prefix: str = Field(default="L6", min_length=1, max_length=8, pattern=r"^[A-Za-z0-9]+$")

    _tz = field_validator("timezone")(_check_tz)


class EditionPatch(TrimmedModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    year: int | None = Field(default=None, ge=2000, le=2100)
    starts_on: date | None = None
    ends_on: date | None = None
    timezone: str | None = Field(default=None, max_length=64)
    reg_prefix: str | None = Field(default=None, min_length=1, max_length=8, pattern=r"^[A-Za-z0-9]+$")
    row_version: int | None = None

    _tz = field_validator("timezone")(_check_tz)


class CategoryIn(TrimmedModel):
    id: int
    name: str | None = Field(default=None, min_length=2, max_length=64)
    sort_order: int | None = None
    gender: str | None = Field(default=None, pattern="^(M|F)$")
    affiliation: str | None = Field(default=None, pattern="^(KSV|NON_KSV)$")


class CategoriesIn(TrimmedModel):
    categories: list[CategoryIn]


class VenueIn(TrimmedModel):
    name: str = Field(min_length=2, max_length=120)
    address: str | None = Field(default=None, max_length=255)


class VenuePatch(TrimmedModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    address: str | None = Field(default=None, max_length=255)
    row_version: int | None = None
