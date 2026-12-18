from __future__ import annotations

from datetime import date

import re

from pydantic import Field, field_validator
from app.core.schemas import TrimmedModel


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _check_email(v: str | None) -> str | None:
    if v is not None and v != "" and not _EMAIL.match(v):
        raise ValueError("Enter a valid email address")
    return v


def _check_dob(v: date | None) -> date | None:
    if v is not None and v > date.today():
        raise ValueError("Date of birth cannot be in the future")
    return v


class ParticipantIn(TrimmedModel):
    edition_id: int
    full_name: str = Field(min_length=2, max_length=120)
    gender: str = Field(pattern="^(M|F)$")
    college_id: int
    dob: date | None = None
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=190)
    registration_no: str | None = Field(default=None, max_length=32)
    confirm_duplicate: bool = False

    _email = field_validator("email")(_check_email)
    _dob = field_validator("dob")(_check_dob)


class ParticipantPatch(TrimmedModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    gender: str | None = Field(default=None, pattern="^(M|F)$")
    college_id: int | None = None
    dob: date | None = None
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=190)
    row_version: int | None = None

    _email = field_validator("email")(_check_email)
    _dob = field_validator("dob")(_check_dob)


class ReasonIn(TrimmedModel):
    reason: str = Field(min_length=3, max_length=500)
