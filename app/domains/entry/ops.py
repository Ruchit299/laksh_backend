"""Idempotent operation batches: POST /sessions/{id}/ops and POST /rounds/{id}/review/ops.

Processing (one transaction per request):
 1. request validation (size, UUIDs, unique op_ids, allowed kinds, scope)    -> 4xx, nothing written
 2. lock the round row, check its status                                     -> 409, nothing written
 3. read the ledger: same hash -> stored outcome (replayed); other hash -> IDEMPOTENCY_KEY_REUSED
 4. each new op in order: ledger row first, validate, lock target, compare expected version, apply
 5. bump data_generation once if scoring-relevant data changed, commit
 A concurrent duplicate op_id surfaces as IntegrityError: roll back, re-run once (now replayed).
"""
from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError, not_found
from app.domains.entry import service as svc
from app.domains.entry.schemas import ENTRY_KINDS, MAX_OPS, REVIEW_KINDS, Op, OpBatch
from app.engine.parse import STATUSES, ParsedValue, parse_value
from app.models import (
    Enrollment, GradeScale, PenaltyEvent, Remark, RoundParticipant, SessionEntry, SyncOperation, Task,
    TaskCategoryRule, TestSession,
)
from app.services.common import bump_data, lock_round

CORRECTION_STATES = ("ENTRY_CLOSED", "UNDER_REVIEW", "APPROVED")
ROSTER_OK = ("ELIGIBLE", "HELD")


def _validate_request(batch: OpBatch, allowed_kinds: set[str]) -> None:
    if len(batch.ops) > MAX_OPS:
        raise AppError("BATCH_TOO_LARGE", f"At most {MAX_OPS} operations per request")
    try:
        uuid.UUID(batch.batch_id)
    except ValueError:
        raise AppError("VALIDATION_FAILED", "batch_id must be a UUID") from None
    seen: set[str] = set()
    for op in batch.ops:
        try:
            uuid.UUID(op.op_id)
        except ValueError:
            raise AppError("VALIDATION_FAILED", f"op_id {op.op_id[:40]} is not a UUID") from None
        if op.op_id in seen:
            raise AppError("VALIDATION_FAILED", f"op_id {op.op_id} appears twice in the batch")
        seen.add(op.op_id)
        if op.kind not in allowed_kinds:
            raise AppError("VALIDATION_FAILED", f"Operation kind {op.kind} is not allowed here")


def _int(d: dict, key: str, required: bool = True) -> int | None:
    v = d.get(key)
    if v is None:
        if required:
            raise AppError("VALIDATION_FAILED", f"target.{key} is required")
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise AppError("VALIDATION_FAILED", f"{key} must be an integer") from None


def _dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except InvalidOperation:
        raise AppError("VALIDATION_FAILED", "Invalid number") from None


class _Ctx:
    """Per-request caches and the checks that need them."""

    def __init__(self, db: Session, p: Principal, round, session: TestSession | None, mode: str):
        self.db, self.p, self.round, self.session, self.mode = db, p, round, session, mode
        self.tasks = {t.id: t for t in db.scalars(select(Task).where(Task.round_id == round.id))}
        self._grades: dict[int, set[str]] = {}
        self._enr: dict[int, Enrollment | None] = {}
        self._roster: dict[int, str | None] = {}
        self.session_members: set[int] | None = None
        if session is not None:
            self.session_members = set(db.scalars(select(SessionEntry.enrollment_id)
                                                  .where(SessionEntry.session_id == session.id)))

    def grades(self, task_id: int) -> set[str]:
        if task_id not in self._grades:
            self._grades[task_id] = set(self.db.scalars(select(GradeScale.grade).where(GradeScale.task_id == task_id)))
        return self._grades[task_id]

    def enrollment(self, enrollment_id: int, perm: str) -> Enrollment:
        if enrollment_id not in self._enr:
            self._enr[enrollment_id] = self.db.get(Enrollment, enrollment_id)
            self._roster[enrollment_id] = self.db.scalar(select(RoundParticipant.status).where(
                RoundParticipant.round_id == self.round.id, RoundParticipant.enrollment_id == enrollment_id))
        e = self._enr[enrollment_id]
        if e is None or e.edition_id != self.round.edition_id:
            raise AppError("NOT_FOUND", "Participant not found in this edition")
        if self.session_members is not None and enrollment_id not in self.session_members:
            raise AppError("BUSINESS_RULE", "Participant is not assigned to this session")
        if self._roster[enrollment_id] is None:
            raise AppError("BUSINESS_RULE", "Participant is not on this round's roster")
        if not self.p.category_allowed(perm, self.round.edition_id, e.category_id):
            raise AppError("OUT_OF_SCOPE", "Participant's category is outside your scope")
        return e

    def writable_participant(self, enrollment_id: int, perm: str) -> Enrollment:
        e = self.enrollment(enrollment_id, perm)
        if e.status in ("WITHDRAWN", "DISQUALIFIED"):
            raise AppError("BUSINESS_RULE", f"Participant is {e.status.lower()}")
        if self._roster[enrollment_id] not in ROSTER_OK:
            raise AppError("BUSINESS_RULE", f"Participant is {self._roster[enrollment_id].lower()} in this round")
        return e

    def value_range(self, task: Task, category_id: int) -> tuple[Decimal | None, Decimal | None, TaskCategoryRule | None]:
        rule = self.db.scalar(select(TaskCategoryRule).where(TaskCategoryRule.task_id == task.id,
                                                             TaskCategoryRule.category_id == category_id))
        lo = rule.min_valid if rule and rule.min_valid is not None else task.min_valid
        hi = rule.max_valid if rule and rule.max_valid is not None else task.max_valid
        return lo, hi, rule


def _result_op(ctx: _Ctx, op: Op, correction: bool) -> tuple[dict, bool]:
    t = op.target or {}
    task = ctx.tasks.get(_int(t, "task_id"))
    if task is None:
        raise AppError("BUSINESS_RULE", "Task does not belong to this round")
    enr = ctx.writable_participant(_int(t, "enrollment_id"), "results.enter")
    attempt_no = _int(t, "attempt_no", required=False) or 1
    if not 1 <= attempt_no <= task.max_attempts:
        raise AppError("VALUE_OUT_OF_RANGE", f"Attempt must be between 1 and {task.max_attempts}")
    if op.expected_version_no is None:
        raise AppError("VALIDATION_FAILED", "expected_version_no is required")
    warnings: list[dict] = []
    if op.kind == "RESULT_CLEAR":
        parsed = ParsedValue(None, None, "CLEARED")
    else:
        v = op.value or {}
        if v.get("unit") and v["unit"] != task.unit:
            raise AppError("VALIDATION_FAILED", f"Unit {v['unit']} does not match the task unit {task.unit}")
        status = str(v.get("status") or "OK").strip().upper()
        if status not in STATUSES or status == "CLEARED":
            raise AppError("VALIDATION_FAILED", f"Unknown status {status}")
        if status != "OK":
            parsed = ParsedValue(None, None, status)
        else:
            raw = v.get("grade") if task.measure == "GRADE" else v.get("num")
            parsed = parse_value(task.measure, task.unit, raw, ctx.grades(task.id) if task.measure == "GRADE" else None)
            if parsed.value_num is not None:
                lo, hi, rule = ctx.value_range(task, enr.category_id)
                if (lo is not None and parsed.value_num < lo) or (hi is not None and parsed.value_num > hi):
                    raise AppError("VALUE_OUT_OF_RANGE", f"Value must be between {lo} and {hi}",
                                   {"min": str(lo) if lo is not None else None, "max": str(hi) if hi is not None else None})
                if rule and ((rule.min_standard is not None and parsed.value_num < rule.min_standard)
                             or (rule.max_standard is not None and parsed.value_num > rule.max_standard)):
                    warnings.append({"code": "OUTSIDE_STANDARD", "message": "Value is outside the category standard"})
    cell, version, conflict = svc.write_result(
        ctx.db, round=ctx.round, task=task, enrollment_id=enr.id, attempt_no=attempt_no,
        session_id=ctx.session.id if ctx.session else None, value_num=parsed.value_num, value_grade=parsed.value_grade,
        status=parsed.status, change_kind="CORRECTION" if correction else "ENTRY", source=op.source or "GRID",
        actor_id=ctx.p.user_id, reason=op.reason, sync_op_id=op.op_id, expected_version_no=op.expected_version_no,
    )
    if conflict:
        return {"outcome": "CONFLICT", "code": "VERSION_CONFLICT", "message": "Changed by someone else",
                "current": conflict}, False
    out = {"outcome": "APPLIED", "cell_id": cell.id, "version_no": version.version_no, "status": version.status}
    if warnings:
        out["warnings"] = warnings
    return out, True


def _penalty_op(ctx: _Ctx, op: Op) -> tuple[dict, bool]:
    t = op.target or {}
    pen = op.penalty or {}
    action = op.kind.removeprefix("PENALTY_")
    perm = "penalties.review" if ctx.mode == "REVIEW" else "results.enter"
    event_id = None
    enrollment_id = task_id = None
    prev_status = None
    if action == "PROPOSE":
        enrollment_id = _int(t, "enrollment_id")
        task_id = _int(t, "task_id", required=False)
        ctx.writable_participant(enrollment_id, perm)
    else:
        event_id = _int(t, "penalty_event_id")
        ev = ctx.db.get(PenaltyEvent, event_id)
        if ev is None or ev.round_id != ctx.round.id:
            raise not_found("Penalty event")
        ctx.enrollment(ev.enrollment_id, perm)
        prev_status = ev.current_status
    count = pen.get("count")
    ev, rev, conflict = svc.penalty_action(
        ctx.db, round=ctx.round, event_id=event_id, enrollment_id=enrollment_id, task_id=task_id, action=action,
        penalty_type_id=_int(pen, "penalty_type_id", required=False), count=int(count) if count is not None else None,
        value_override=_dec(pen.get("value_override")), source="COACH" if ctx.mode == "REVIEW" else "ENTRY",
        source_text=op.source_text, reason=op.reason, actor_id=ctx.p.user_id,
        expected_revision_no=op.expected_revision_no, sync_op_id=op.op_id,
    )
    if conflict:
        return {"outcome": "CONFLICT", "code": "REVISION_CONFLICT", "message": "Changed by someone else",
                "current": conflict}, False
    scoring_changed = rev.status_after == "CONFIRMED" or prev_status == "CONFIRMED"
    return {"outcome": "APPLIED", "penalty_event_id": ev.id, "revision_no": rev.revision_no,
            "status": rev.status_after}, scoring_changed


def _remark_op(ctx: _Ctx, op: Op) -> tuple[dict, bool]:
    if not ctx.p.allowed("remarks.write", edition_id=ctx.round.edition_id, round_id=ctx.round.id,
                         session_id=ctx.session.id if ctx.session else None):
        raise AppError("FORBIDDEN", "Missing permission remarks.write")
    t = op.target or {}
    rm_in = op.remark or {}
    action = op.kind.removeprefix("REMARK_")
    remark_id = enrollment_id = task_id = None
    if action == "ADD":
        enrollment_id = _int(t, "enrollment_id")
        task_id = _int(t, "task_id", required=False)
        ctx.enrollment(enrollment_id, "remarks.write")
    else:
        remark_id = _int(t, "remark_id")
        rm = ctx.db.get(Remark, remark_id)
        if rm is None or rm.round_id != ctx.round.id:
            raise not_found("Remark")
        ctx.enrollment(rm.enrollment_id, "remarks.write")
    rm, rev, conflict = svc.remark_action(
        ctx.db, round=ctx.round, remark_id=remark_id, enrollment_id=enrollment_id, task_id=task_id, action=action,
        kind=rm_in.get("kind"), body=rm_in.get("body"), reason=op.reason, actor_id=ctx.p.user_id,
        expected_revision_no=op.expected_revision_no, sync_op_id=op.op_id,
    )
    if conflict:
        return {"outcome": "CONFLICT", "code": "REVISION_CONFLICT", "message": "Changed by someone else",
                "current": conflict}, False
    return {"outcome": "APPLIED", "remark_id": rm.id, "revision_no": rev.revision_no, "status": rev.status_after}, False


def _target_key(op: Op) -> str:
    parts = ",".join(f"{k}={op.target[k]}" for k in sorted(op.target or {}))
    return f"{op.kind}:{parts}"[:120]


def _run(db: Session, p: Principal, batch: OpBatch, mode: str, session_id: int | None, round_id: int | None) -> dict:
    session = None
    if mode == "ENTRY":
        session = db.get(TestSession, session_id)
        if session is None:
            raise not_found("Session")
        round_id = session.round_id
    r = lock_round(db, round_id)
    correction = False
    if mode == "ENTRY":
        p.check("results.enter", edition_id=r.edition_id, round_id=r.id, session_id=session.id)
        if r.status == "LOCKED":
            raise AppError("ROUND_LOCKED", "Round is locked")
        if r.status in CORRECTION_STATES:
            if not p.allowed("results.correct", edition_id=r.edition_id, round_id=r.id, session_id=session.id):
                raise AppError("ROUND_NOT_OPEN", "Entry is closed; corrections need the results.correct permission")
            correction = True
        elif r.status != "OPEN":
            raise AppError("ROUND_NOT_OPEN", "Round is not open for entry")
    else:
        p.check("penalties.review", edition_id=r.edition_id, round_id=r.id)
        if r.status == "LOCKED":
            raise AppError("ROUND_LOCKED", "Round is locked")
        if r.status == "DRAFT":
            raise AppError("ROUND_NOT_OPEN", "Round is not open")

    ids = [op.op_id for op in batch.ops]
    existing = {s.op_id: s for s in db.scalars(select(SyncOperation).where(SyncOperation.op_id.in_(ids)))} if ids else {}
    ctx = _Ctx(db, p, r, session, mode)
    results: list[dict] = []
    changed = False
    for op in batch.ops:
        h = op.request_hash()
        ex = existing.get(op.op_id)
        if ex is not None:
            if ex.request_hash == h and ex.user_id == p.user_id:
                results.append({**ex.result, "replayed": True})
            else:
                results.append({"op_id": op.op_id, "outcome": "REJECTED", "code": "IDEMPOTENCY_KEY_REUSED",
                                "message": "This op_id was already used for a different operation", "replayed": False})
            continue
        ledger = SyncOperation(op_id=op.op_id, user_id=p.user_id, batch_id=batch.batch_id, round_id=r.id,
                               session_id=session.id if session else None, kind=op.kind, target_key=_target_key(op),
                               request_hash=h, outcome="REJECTED", outcome_code=None, result=None)
        db.add(ledger)
        db.flush()  # first: versions/revisions reference it; a concurrent duplicate fails here
        try:
            if correction and not (op.reason or "").strip():
                raise AppError("VALIDATION_FAILED", "A reason is required for corrections after entry closes")
            if op.kind.startswith("RESULT_"):
                res, ch = _result_op(ctx, op, correction)
            elif op.kind.startswith("PENALTY_"):
                res, ch = _penalty_op(ctx, op)
            else:
                res, ch = _remark_op(ctx, op)
            changed = changed or ch
        except AppError as e:
            res = {"outcome": "REJECTED", "code": e.code, "message": e.message}
            if e.details is not None:
                res["details"] = e.details
        res = {"op_id": op.op_id, **res}
        ledger.outcome, ledger.outcome_code, ledger.result = res["outcome"], res.get("code"), res
        results.append({**res, "replayed": False})
    if changed:
        bump_data(db, r, p.user_id, "results corrected" if correction else "results entered")
    db.flush()
    return {"batch_id": batch.batch_id, "results": results}


def process_batch(db: Session, p: Principal, batch: OpBatch, *, mode: str, session_id: int | None = None,
                  round_id: int | None = None) -> dict:
    _validate_request(batch, ENTRY_KINDS if mode == "ENTRY" else REVIEW_KINDS)
    for attempt in (1, 2):
        try:
            out = _run(db, p, batch, mode, session_id, round_id)
            db.commit()
            return out
        except IntegrityError:
            db.rollback()
            if attempt == 2:
                raise AppError("VERSION_CONFLICT", "Concurrent update, please retry") from None
        except Exception:
            db.rollback()
            raise
    raise AssertionError("unreachable")
