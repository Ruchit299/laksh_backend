"""Reusable writers for result versions, penalty revisions and remark revisions.

Identity row + insert-only revision pattern. None of these commit or bump data_generation; the caller
(ops batch, import commit) does that once per transaction. Conflicts are returned, not raised; business
rule violations raise AppError (the ops batch turns them into per-op REJECTED outcomes).
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, not_found
from app.models import (
    PenaltyEvent, PenaltyEventRevision, PenaltyRule, PenaltyType, Remark, RemarkRevision, ResultCell, Round, Task,
    TaskResultVersion,
)
from app.services.audit import audit
from app.services.common import dec_out

REMARK_KINDS = {"GENERAL", "TECHNICAL", "RULE_VIOLATION", "PERFORMANCE", "DQ_FLAG"}
MAX_REMARK = 1000


# ------------------------------------------------------------------------------------------- results
def cell_state(db: Session, cell: ResultCell) -> dict:
    v = db.get(TaskResultVersion, cell.current_version_id) if cell.current_version_id else None
    return {"cell_id": cell.id, "version_no": cell.current_version_no,
            "value": dec_out(v.value_num) if v else None, "grade": v.value_grade if v else None,
            "status": v.status if v else None, "unit": v.unit if v else None}


def get_cell(db: Session, task_id: int, enrollment_id: int, attempt_no: int, lock: bool = True) -> ResultCell | None:
    stmt = select(ResultCell).where(ResultCell.task_id == task_id, ResultCell.enrollment_id == enrollment_id,
                                    ResultCell.attempt_no == attempt_no)
    if lock:
        stmt = stmt.with_for_update()
    return db.scalar(stmt)


def write_result(
    db: Session, *, round: Round, task: Task, enrollment_id: int, attempt_no: int, session_id: int | None,
    value_num: Decimal | None, value_grade: str | None, status: str, change_kind: str, source: str, actor_id: int,
    reason: str | None = None, import_batch_id: int | None = None, sync_op_id: str | None = None,
    expected_version_no: int | None = None, lock: bool = True,
) -> tuple[ResultCell, TaskResultVersion | None, dict | None]:
    if task.round_id != round.id:
        raise AppError("BUSINESS_RULE", "Task does not belong to this round")
    if not 1 <= attempt_no <= task.max_attempts:
        raise AppError("VALUE_OUT_OF_RANGE", f"Attempt must be between 1 and {task.max_attempts}")
    cell = get_cell(db, task.id, enrollment_id, attempt_no, lock)
    if cell is None:
        # first value: create the identity row. A concurrent creator makes flush raise IntegrityError;
        # the batch handler rolls back and retries, finding the row the second time.
        cell = ResultCell(round_id=round.id, task_id=task.id, enrollment_id=enrollment_id, attempt_no=attempt_no,
                          session_id=session_id, current_version_no=0, created_by=actor_id)
        db.add(cell)
        db.flush()
    if expected_version_no is not None and expected_version_no != cell.current_version_no:
        return cell, None, cell_state(db, cell)
    if status == "CLEARED":
        value_num, value_grade = None, None
    v = TaskResultVersion(
        cell_id=cell.id, version_no=cell.current_version_no + 1, value_num=value_num, value_grade=value_grade,
        unit=task.unit, status=status, change_kind=change_kind, reason=(reason or None) and reason[:500],
        source=source, import_batch_id=import_batch_id, sync_op_id=sync_op_id, actor_id=actor_id,
    )
    db.add(v)
    db.flush()
    cell.current_version_id = v.id
    cell.current_version_no = v.version_no
    cell.current_status = status
    if session_id and not cell.session_id:
        cell.session_id = session_id
    audit(db, actor_id, f"RESULT_{change_kind}", "result_cell", cell.id,
          after={"version_id": v.id, "version_no": v.version_no}, edition_id=round.edition_id)
    return cell, v, None


# ----------------------------------------------------------------------------------------- penalties
def find_rule(db: Session, round: Round, penalty_type_id: int, task_id: int | None) -> PenaltyRule | None:
    base = select(PenaltyRule).where(PenaltyRule.round_id == round.id, PenaltyRule.rule_version == round.rule_version,
                                     PenaltyRule.penalty_type_id == penalty_type_id)
    if task_id:
        r = db.scalar(base.where(PenaltyRule.task_key == task_id))
        if r:
            return r
    return db.scalar(base.where(PenaltyRule.target == "ROUND_TOTAL"))


def _check_type(db: Session, round: Round, penalty_type_id: int) -> PenaltyType:
    pt = db.get(PenaltyType, penalty_type_id)
    if pt is None or pt.edition_id != round.edition_id:
        raise AppError("VALIDATION_FAILED", "Unknown penalty type for this edition")
    return pt


def _require_rule(db: Session, round: Round, pt: PenaltyType, task_id: int | None, count: int,
                  value_override: Decimal | None) -> PenaltyRule:
    rule = find_rule(db, round, pt.id, task_id)
    if rule is None:
        raise AppError("CONFIG_INCOMPLETE", f"No penalty rule configured for {pt.code} on this target in rule "
                                            f"version {round.rule_version}")
    if pt.effect != "DISQUALIFY" and rule.value is None and value_override is None:
        raise AppError("CONFIG_INCOMPLETE", f"Penalty {pt.code} has no configured value")
    if rule.max_count is not None and count > rule.max_count:
        raise AppError("VALUE_OUT_OF_RANGE", f"Count exceeds the maximum of {rule.max_count}")
    return rule


def _check_override_value(pt: PenaltyType, v: Decimal | None) -> None:
    if v is None:
        return
    if pt.effect == "DISQUALIFY":
        raise AppError("VALIDATION_FAILED", "Disqualification has no value")
    if v <= 0:
        raise AppError("VALUE_OUT_OF_RANGE", "Override value must be positive")
    if pt.value_unit == "PERCENT" and v > 100:
        raise AppError("VALUE_OUT_OF_RANGE", "Percent must be at most 100")


TRANSITIONS = {
    "EDIT": ({"PROPOSED"}, "PROPOSED"),
    "CONFIRM": ({"PROPOSED"}, "CONFIRMED"),
    "REJECT": ({"PROPOSED"}, "REJECTED"),
    "OVERRIDE": ({"PROPOSED", "CONFIRMED"}, "CONFIRMED"),
    "WITHDRAW": ({"PROPOSED", "CONFIRMED", "REJECTED"}, "WITHDRAWN"),
    "REOPEN": ({"REJECTED", "CONFIRMED", "WITHDRAWN"}, "PROPOSED"),
}


def penalty_state(db: Session, ev: PenaltyEvent) -> dict:
    rev = db.get(PenaltyEventRevision, ev.current_revision_id) if ev.current_revision_id else None
    return {"penalty_event_id": ev.id, "revision_no": ev.current_revision_no, "status": ev.current_status,
            "penalty_type_id": rev.penalty_type_id if rev else None, "count": rev.count if rev else None,
            "value_override": dec_out(rev.value_override) if rev else None}


def penalty_action(
    db: Session, *, round: Round, event_id: int | None, enrollment_id: int | None, task_id: int | None, action: str,
    penalty_type_id: int | None, count: int | None, value_override: Decimal | None, source: str,
    source_text: str | None, reason: str | None, actor_id: int, expected_revision_no: int | None,
    import_batch_id: int | None = None, sync_op_id: str | None = None,
) -> tuple[PenaltyEvent, PenaltyEventRevision | None, dict | None]:
    reason = (reason or "").strip() or None
    if action == "PROPOSE":
        if penalty_type_id is None or enrollment_id is None:
            raise AppError("VALIDATION_FAILED", "Penalty type and participant are required")
        pt = _check_type(db, round, penalty_type_id)
        count = 1 if count is None else count
        if count < 1:
            raise AppError("VALUE_OUT_OF_RANGE", "Count must be at least 1")
        if task_id is not None:
            t = db.get(Task, task_id)
            if t is None or t.round_id != round.id:
                raise AppError("BUSINESS_RULE", "Task does not belong to this round")
        rule = find_rule(db, round, pt.id, task_id)
        if rule and rule.max_count is not None and count > rule.max_count:
            raise AppError("VALUE_OUT_OF_RANGE", f"Count exceeds the maximum of {rule.max_count}")
        ev = PenaltyEvent(round_id=round.id, enrollment_id=enrollment_id, task_id=task_id, current_revision_no=0,
                          current_status="PROPOSED", created_by=actor_id)
        db.add(ev)
        db.flush()
        status_after = "PROPOSED"
        prev = None
    else:
        if event_id is None:
            raise AppError("VALIDATION_FAILED", "penalty_event_id is required")
        ev = db.scalar(select(PenaltyEvent).where(PenaltyEvent.id == event_id).with_for_update())
        if ev is None or ev.round_id != round.id:
            raise not_found("Penalty event")
        if expected_revision_no is not None and expected_revision_no != ev.current_revision_no:
            return ev, None, penalty_state(db, ev)
        if action not in TRANSITIONS:
            raise AppError("VALIDATION_FAILED", f"Unknown penalty action {action}")
        allowed, status_after = TRANSITIONS[action]
        if ev.current_status not in allowed:
            raise AppError("INVALID_STATE", f"Cannot {action.lower()} a {ev.current_status.lower()} penalty")
        prev = db.get(PenaltyEventRevision, ev.current_revision_id)
        if action in ("REJECT", "OVERRIDE", "REOPEN") and not reason:
            raise AppError("VALIDATION_FAILED", "A reason is required")
        if action == "WITHDRAW" and round.status != "OPEN" and not reason:
            raise AppError("VALIDATION_FAILED", "A reason is required once entry is closed")
        penalty_type_id = penalty_type_id if (penalty_type_id and action in ("EDIT", "OVERRIDE")) else prev.penalty_type_id
        pt = _check_type(db, round, penalty_type_id)
        count = count if (count is not None and action in ("EDIT", "OVERRIDE")) else prev.count
        if count < 1:
            raise AppError("VALUE_OUT_OF_RANGE", "Count must be at least 1")
        if action == "OVERRIDE":
            if value_override is None:
                value_override = prev.value_override
        else:
            value_override = prev.value_override
        _check_override_value(pt, value_override)
        if action in ("CONFIRM", "OVERRIDE"):
            _require_rule(db, round, pt, ev.task_id, count, value_override)
        source_text = source_text or prev.source_text
    rev = PenaltyEventRevision(
        penalty_event_id=ev.id, revision_no=ev.current_revision_no + 1, action=action, penalty_type_id=pt.id,
        count=count, value_override=value_override, status_after=status_after, source=source,
        source_text=(source_text or None) and source_text[:500], reason=reason and reason[:500],
        import_batch_id=import_batch_id, sync_op_id=sync_op_id, actor_id=actor_id,
    )
    db.add(rev)
    db.flush()
    ev.current_revision_id, ev.current_revision_no, ev.current_status = rev.id, rev.revision_no, status_after
    audit(db, actor_id, f"PENALTY_{action}", "penalty_event", ev.id,
          after={"revision_id": rev.id, "revision_no": rev.revision_no}, edition_id=round.edition_id)
    return ev, rev, None


# ------------------------------------------------------------------------------------------- remarks
def remark_state(db: Session, rm: Remark) -> dict:
    rev = db.get(RemarkRevision, rm.current_revision_id) if rm.current_revision_id else None
    return {"remark_id": rm.id, "revision_no": rm.current_revision_no, "status": rm.current_status,
            "kind": rev.kind if rev else None, "body": rev.body if rev else None}


def remark_action(
    db: Session, *, round: Round, remark_id: int | None, enrollment_id: int | None, task_id: int | None, action: str,
    kind: str | None, body: str | None, reason: str | None, actor_id: int, expected_revision_no: int | None,
    sync_op_id: str | None = None,
) -> tuple[Remark, RemarkRevision | None, dict | None]:
    body = (body or "").strip()
    if kind is not None and kind not in REMARK_KINDS:
        raise AppError("VALIDATION_FAILED", f"Unknown remark kind {kind}")
    if len(body) > MAX_REMARK:
        raise AppError("VALIDATION_FAILED", f"Remark is limited to {MAX_REMARK} characters")
    if action == "ADD":
        if not body:
            raise AppError("VALIDATION_FAILED", "Remark text is required")
        if enrollment_id is None:
            raise AppError("VALIDATION_FAILED", "Participant is required")
        if task_id is not None:
            t = db.get(Task, task_id)
            if t is None or t.round_id != round.id:
                raise AppError("BUSINESS_RULE", "Task does not belong to this round")
        rm = Remark(round_id=round.id, enrollment_id=enrollment_id, task_id=task_id, current_revision_no=0,
                    current_status="ACTIVE", created_by=actor_id)
        db.add(rm)
        db.flush()
        kind, status_after = kind or "GENERAL", "ACTIVE"
    else:
        if remark_id is None:
            raise AppError("VALIDATION_FAILED", "remark_id is required")
        rm = db.scalar(select(Remark).where(Remark.id == remark_id).with_for_update())
        if rm is None or rm.round_id != round.id:
            raise not_found("Remark")
        if expected_revision_no is not None and expected_revision_no != rm.current_revision_no:
            return rm, None, remark_state(db, rm)
        if rm.current_status != "ACTIVE":
            raise AppError("INVALID_STATE", "Remark is withdrawn")
        prev = db.get(RemarkRevision, rm.current_revision_id)
        if action == "EDIT":
            if not body:
                raise AppError("VALIDATION_FAILED", "Remark text is required")
            kind, status_after = kind or prev.kind, "ACTIVE"
        elif action == "WITHDRAW":
            kind, body, status_after = prev.kind, prev.body, "WITHDRAWN"
            if round.status != "OPEN" and not (reason or "").strip():
                raise AppError("VALIDATION_FAILED", "A reason is required once entry is closed")
        else:
            raise AppError("VALIDATION_FAILED", f"Unknown remark action {action}")
    rev = RemarkRevision(remark_id=rm.id, revision_no=rm.current_revision_no + 1, action=action, kind=kind, body=body,
                         status_after=status_after, reason=((reason or "").strip() or None), sync_op_id=sync_op_id,
                         actor_id=actor_id)
    db.add(rev)
    db.flush()
    rm.current_revision_id, rm.current_revision_no, rm.current_status = rev.id, rev.revision_no, status_after
    audit(db, actor_id, f"REMARK_{action}", "remark", rm.id, after={"revision_id": rev.id,
                                                                     "revision_no": rev.revision_no},
          edition_id=round.edition_id)
    return rm, rev, None
