"""Cut-off config, tie/held resolution, approval, lock, promotion, reopen, overrides."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy.orm import Session

from app.auth.deps import require, require_any
from app.auth.principal import Principal
from app.core.db import get_db
from app.domains.qualification import service as qs
from app.domains.scoring import service as sv

router = APIRouter(tags=["qualification"])


class ConfigIn(TrimmedModel):
    qualify_count: int = Field(ge=0, le=100000)
    cutoff_tie_policy: Literal["MANUAL", "INCLUDE_ALL", "STRICT_N"]
    row_version: int | None = None


class ResolutionIn(TrimmedModel):
    enrollment_id: int
    decision: Literal["QUALIFIED", "ELIMINATED", "HELD"]
    reason: str = Field(min_length=3, max_length=500)


class ResolveIn(TrimmedModel):
    decisions: list[ResolutionIn] = Field(min_length=1, max_length=500)


class ReasonOpt(TrimmedModel):
    reason: str | None = Field(default=None, max_length=500)


class ReasonReq(TrimmedModel):
    reason: str = Field(min_length=3, max_length=500)


class OverrideIn(TrimmedModel):
    status: Literal["QUALIFIED", "ELIMINATED", "ELIGIBLE"]
    reason: str = Field(min_length=3, max_length=500)


class AdmitIn(TrimmedModel):
    enrollment_id: int
    reason: str = Field(min_length=3, max_length=500)


@router.put("/rounds/{round_id}/categories/{category_id}/config")
def set_config(round_id: int, category_id: int, body: ConfigIn, p: Principal = Depends(require("qualification.decide")),
               db: Session = Depends(get_db)):
    return qs.set_config(db, p, round_id, category_id, body.qualify_count, body.cutoff_tie_policy, body.row_version)


@router.get("/rounds/{round_id}/categories/{category_id}/decisions")
def preview_decisions(round_id: int, category_id: int, p: Principal = Depends(require("rankings.read")),
                      db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    cat = qs.get_category(db, r, category_id)
    decisions, blockers = qs.category_decisions(db, r, cat)
    return {"decisions": decisions, "blockers": blockers, "can_approve": not blockers and r.status == "UNDER_REVIEW",
            "resolutions": sv.pending_resolutions(db, r, cat.id)}


@router.post("/rounds/{round_id}/categories/{category_id}/resolve-ties")
def resolve_ties(round_id: int, category_id: int, body: ResolveIn,
                 p: Principal = Depends(require("qualification.decide")), db: Session = Depends(get_db)):
    return qs.resolve(db, p, round_id, category_id, [d.model_dump() for d in body.decisions])


@router.post("/rounds/{round_id}/categories/{category_id}/approve")
def approve(round_id: int, category_id: int, body: ReasonOpt | None = None,
            p: Principal = Depends(require("qualification.decide")), db: Session = Depends(get_db)):
    return qs.approve(db, p, round_id, category_id, body.reason if body else None)


@router.post("/rounds/{round_id}/categories/{category_id}/reject")
def reject(round_id: int, category_id: int, body: ReasonReq, p: Principal = Depends(require("qualification.decide")),
           db: Session = Depends(get_db)):
    return qs.reject(db, p, round_id, category_id, body.reason)


@router.post("/rounds/{round_id}/lock")
def lock(round_id: int, p: Principal = Depends(require("rounds.lock")), db: Session = Depends(get_db)):
    return qs.lock(db, p, round_id)


@router.post("/rounds/{round_id}/promote")
def promote(round_id: int, p: Principal = Depends(require("rounds.lock")), db: Session = Depends(get_db)):
    return qs.promote(db, p, round_id)


@router.post("/rounds/{round_id}/reopen")
def reopen(round_id: int, body: ReasonReq, p: Principal = Depends(require("rounds.reopen")),
           db: Session = Depends(get_db)):
    return qs.reopen(db, p, round_id, body.reason)


@router.post("/round-participants/{rp_id}/override")
def override(rp_id: int, body: OverrideIn, p: Principal = Depends(require("rounds.reopen")),
             db: Session = Depends(get_db)):
    return qs.override(db, p, rp_id, body.status, body.reason)


@router.post("/rounds/{round_id}/participants/override")
def admit(round_id: int, body: AdmitIn, p: Principal = Depends(require("rounds.reopen")),
          db: Session = Depends(get_db)):
    return qs.admit(db, p, round_id, body.enrollment_id, body.reason)


@router.get("/rounds/{round_id}/approvals")
def approvals(round_id: int, p: Principal = Depends(require_any("rankings.read", "qualification.decide")),
              db: Session = Depends(get_db)):
    r = sv.get_round(db, round_id)
    return {"round_status": r.status, "items": qs.approvals_history(db, r)}


@router.get("/rounds/{round_id}/qualification-decisions")
def decisions(round_id: int, p: Principal = Depends(require("rankings.read")), db: Session = Depends(get_db)):
    return {"items": qs.decisions_list(db, sv.get_round(db, round_id))}
