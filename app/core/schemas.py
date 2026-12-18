"""Shared request-model base: strips surrounding whitespace *before* length checks, so a name or reason of
only spaces is rejected (min_length) instead of being stored as an empty string."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class TrimmedModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
