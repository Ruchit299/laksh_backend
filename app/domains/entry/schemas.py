"""Request schemas for operation batches (blueprint Rev 2 section 6)."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

MAX_OPS = 200
ENTRY_KINDS = {"RESULT_SET", "RESULT_CLEAR", "PENALTY_PROPOSE", "PENALTY_EDIT", "PENALTY_WITHDRAW", "REMARK_ADD",
               "REMARK_EDIT", "REMARK_WITHDRAW"}
REVIEW_KINDS = {"PENALTY_CONFIRM", "PENALTY_REJECT", "PENALTY_OVERRIDE", "PENALTY_PROPOSE", "PENALTY_REOPEN",
                "PENALTY_WITHDRAW"}


class Op(BaseModel):
    op_id: str = Field(min_length=36, max_length=36)
    kind: str
    target: dict[str, Any] = {}
    expected_version_no: int | None = None
    expected_revision_no: int | None = None
    value: dict[str, Any] | None = None  # {"num": "7.37"} | {"grade": "S"} | {"status": "FOUL"}; optional "unit"
    penalty: dict[str, Any] | None = None  # {"penalty_type_id", "count", "value_override"}
    remark: dict[str, Any] | None = None  # {"kind", "body"}
    reason: str | None = Field(default=None, max_length=500)
    source: str | None = Field(default=None, pattern="^(GRID|CARD|OFFLINE)$")
    source_text: str | None = Field(default=None, max_length=500)

    def request_hash(self) -> str:
        body = self.model_dump(exclude={"op_id"})
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


class OpBatch(BaseModel):
    batch_id: str = Field(min_length=36, max_length=36)
    ops: list[Op]
