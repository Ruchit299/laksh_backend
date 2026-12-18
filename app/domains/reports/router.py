"""/api/reports/{type}.{xlsx|pdf}, session sheets (/api/sessions/{id}/sheet.xlsx|pdf), full edition export."""
from __future__ import annotations

import io
import os
from datetime import date

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError, not_found
from app.domains.reports import service as rs
from app.excel.templates import UNIT_LABEL, session_sheet_xlsx, task_header
from app.excel.writer import export_tables, report_xlsx
from app.models import (
    AppSetting, AuditLog, CalcResult, CalcTaskResult, Category, College, CollegeAlias, Edition, Enrollment, File,
    GradeScale, ImportBatch, ImportMappingProfile, ImportRow, Participant, PenaltyAlias, PenaltyEvent,
    PenaltyEventRevision, PenaltyRule, PenaltyType, QualificationDecision, Ranking, Remark, RemarkRevision,
    ResultCell, Round, RoundApproval, RoundCategoryConfig, RoundParticipant, ScoringProfile, SessionEntry,
    SyncOperation, Task, TaskCategoryRule, TaskResultVersion, TestSession, University, User, UserRole, UserScope,
    Venue,
)
from app.pdf.layouts import report_pdf, session_sheet_pdf
from app.services.audit import audit

router = APIRouter(tags=["reports"])
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _stream(data: bytes, filename: str, media: str) -> StreamingResponse:
    return StreamingResponse(io.BytesIO(data), media_type=media,
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/reports/{report_file}")
def get_report(report_file: str, edition_id: int | None = None, round_id: int | None = None,
               category_id: int | None = None, college_id: int | None = None, enrollment_id: int | None = None,
               batch_id: int | None = None, p: Principal = Depends(require("reports.read")),
               db: Session = Depends(get_db)):
    name, _, fmt = report_file.rpartition(".")
    if fmt not in ("xlsx", "pdf") or name not in rs.BUILDERS:
        raise AppError("NOT_FOUND", f"Unknown report '{report_file}'", {"types": list(rs.BUILDERS)})
    ed = rs.edition_of(db, edition_id=edition_id, round_id=round_id, enrollment_id=enrollment_id, batch_id=batch_id)
    if ed is None:
        raise AppError("VALIDATION_FAILED", "edition_id (or round_id / enrollment_id / batch_id) is required")
    p.check("reports.read", edition_id=ed, round_id=round_id, category_id=category_id)
    rep = rs.BUILDERS[name](db, p, edition_id=ed, round_id=round_id, category_id=category_id, college_id=college_id,
                            enrollment_id=enrollment_id, batch_id=batch_id)
    if fmt == "xlsx":
        return _stream(report_xlsx(rep), f"{rep.filename}.xlsx", XLSX)
    return _stream(report_pdf(rep), f"{rep.filename}.pdf", "application/pdf")


def _sheet_context(db: Session, p: Principal, session_id: int):
    s = db.get(TestSession, session_id)
    if s is None:
        raise not_found("Session")
    r = db.get(Round, s.round_id)
    p.check("sessions.read", edition_id=r.edition_id, round_id=r.id, session_id=s.id)
    ed = db.get(Edition, r.edition_id)
    venue = db.get(Venue, s.venue_id)
    tasks = list(db.scalars(select(Task).where(Task.round_id == r.id).order_by(Task.sort_order, Task.id)))
    grades: dict[int, list[str]] = {}
    for g in db.scalars(select(GradeScale).where(GradeScale.task_id.in_([t.id for t in tasks] or [-1]))
                        .order_by(GradeScale.ordinal)):
        grades.setdefault(g.task_id, []).append(g.grade)
    q = (select(SessionEntry, Enrollment, Participant, College, Category)
         .join(Enrollment, Enrollment.id == SessionEntry.enrollment_id)
         .join(Participant, Participant.id == Enrollment.participant_id)
         .join(College, College.id == Enrollment.college_id)
         .join(Category, Category.id == Enrollment.category_id)
         .where(SessionEntry.session_id == s.id).order_by(SessionEntry.sr_no))
    entries = [{"enrollment_id": e.id, "sr_no": se.sr_no, "reg_no": e.registration_no, "name": pt.full_name,
                "college": c.name, "category": cat.name} for se, e, pt, c, cat in db.execute(q)]
    return ed, r, s, venue, tasks, grades, entries


def _sheet_name(r: Round, s: TestSession, ext: str) -> str:
    return f"{r.code}-{s.session_date:%Y%m%d}-{s.slot_label.replace(' ', '')}-session{s.id}.{ext}"


@router.get("/sessions/{session_id}/sheet.xlsx")
def session_sheet_excel(session_id: int, p: Principal = Depends(require("sessions.read")),
                        db: Session = Depends(get_db)):
    ed, r, s, venue, tasks, grades, entries = _sheet_context(db, p, session_id)
    data = session_sheet_xlsx(edition=ed, round_=r, session=s, venue=venue, tasks=tasks, grades=grades,
                              entries=entries)
    return _stream(data, _sheet_name(r, s, "xlsx"), XLSX)


@router.get("/sessions/{session_id}/sheet.pdf")
def session_sheet_print(session_id: int, p: Principal = Depends(require("sessions.read")),
                        db: Session = Depends(get_db)):
    ed, r, s, venue, tasks, grades, entries = _sheet_context(db, p, session_id)
    cols = ["SR", "Reg No", "Name", "College"] + [task_header(t) for t in tasks] + ["Remarks"]
    widths = [3, 7, 16, 16] + [7] * len(tasks) + [16]
    rows = [[e["sr_no"], e["reg_no"], e["name"], e["college"]] + [""] * len(tasks) + [""] for e in entries]
    title = [ed.name.upper(), f"{r.name} ({r.code})",
             f"Venue: {venue.name}    Date: {s.session_date:%d-%m-%Y}    Slot: {s.slot_label}    Session #{s.id}",
             "Times in seconds (e.g. 7.37). Write FOUL / DNS / DNF / DQ when applicable; penalties in Remarks."]
    hints = [f"{t.name}: " + ("/".join(grades.get(t.id, [])) if t.measure == "GRADE" else UNIT_LABEL.get(t.unit, ""))
             for t in tasks if t.measure == "GRADE"]
    data = session_sheet_pdf(title + hints, cols, rows, widths, f"{r.code} session {s.id} - {date.today():%d-%m-%Y}")
    return _stream(data, _sheet_name(r, s, "pdf"), "application/pdf")


@router.get("/editions/{edition_id}/export.xlsx")
def edition_export(edition_id: int, p: Principal = Depends(require("admin.backup")), db: Session = Depends(get_db)):
    ed = db.get(Edition, edition_id)
    if ed is None:
        raise not_found("Edition")
    rids = select(Round.id).where(Round.edition_id == edition_id)
    eids = select(Enrollment.id).where(Enrollment.edition_id == edition_id)
    tids = select(Task.id).where(Task.round_id.in_(rids))
    sids = select(TestSession.id).where(TestSession.round_id.in_(rids))
    cids = select(ResultCell.id).where(ResultCell.round_id.in_(rids))
    pev = select(PenaltyEvent.id).where(PenaltyEvent.round_id.in_(rids))
    rem = select(Remark.id).where(Remark.round_id.in_(rids))
    bids = select(ImportBatch.id).where(ImportBatch.edition_id == edition_id)
    tables = [
        ("editions", Edition, Edition.id == edition_id, set()),
        ("categories", Category, Category.edition_id == edition_id, set()),
        ("universities", University, None, set()),
        ("colleges", College, None, set()),
        ("college_aliases", CollegeAlias, None, set()),
        ("venues", Venue, None, set()),
        ("users", User, None, {"password_hash", "email_norm"}),
        ("user_roles", UserRole, None, set()),
        ("user_scopes", UserScope, or_(UserScope.edition_id == edition_id), set()),
        ("app_settings", AppSetting, None, set()),
        ("participants", Participant, Participant.id.in_(select(Enrollment.participant_id)
                                                         .where(Enrollment.edition_id == edition_id)), set()),
        ("enrollments", Enrollment, Enrollment.edition_id == edition_id, {"qr_token"}),
        ("rounds", Round, Round.edition_id == edition_id, set()),
        ("round_category_config", RoundCategoryConfig, RoundCategoryConfig.round_id.in_(rids), set()),
        ("tasks", Task, Task.round_id.in_(rids), set()),
        ("task_category_rules", TaskCategoryRule, TaskCategoryRule.task_id.in_(tids), set()),
        ("grade_scales", GradeScale, GradeScale.task_id.in_(tids), set()),
        ("scoring_profiles", ScoringProfile, ScoringProfile.round_id.in_(rids), set()),
        ("test_sessions", TestSession, TestSession.round_id.in_(rids), set()),
        ("session_entries", SessionEntry, SessionEntry.session_id.in_(sids), set()),
        ("round_participants", RoundParticipant, RoundParticipant.round_id.in_(rids), set()),
        ("result_cells", ResultCell, ResultCell.round_id.in_(rids), set()),
        ("task_result_versions", TaskResultVersion, TaskResultVersion.cell_id.in_(cids), set()),
        ("penalty_types", PenaltyType, PenaltyType.edition_id == edition_id, set()),
        ("penalty_rules", PenaltyRule, PenaltyRule.round_id.in_(rids), set()),
        ("penalty_aliases", PenaltyAlias, PenaltyAlias.edition_id == edition_id, set()),
        ("penalty_events", PenaltyEvent, PenaltyEvent.round_id.in_(rids), set()),
        ("penalty_event_revisions", PenaltyEventRevision, PenaltyEventRevision.penalty_event_id.in_(pev), set()),
        ("remarks", Remark, Remark.round_id.in_(rids), set()),
        ("remark_revisions", RemarkRevision, RemarkRevision.remark_id.in_(rem), set()),
        ("calc_task_results", CalcTaskResult, CalcTaskResult.round_id.in_(rids), set()),
        ("calc_results", CalcResult, CalcResult.round_id.in_(rids), set()),
        ("rankings", Ranking, Ranking.round_id.in_(rids), set()),
        ("qualification_decisions", QualificationDecision, QualificationDecision.round_id.in_(rids), set()),
        ("round_approvals", RoundApproval, RoundApproval.round_id.in_(rids), set()),
        ("files", File, File.edition_id == edition_id, set()),
        ("import_batches", ImportBatch, ImportBatch.edition_id == edition_id, set()),
        ("import_rows", ImportRow, ImportRow.batch_id.in_(bids), set()),
        ("import_mapping_profiles", ImportMappingProfile, ImportMappingProfile.edition_id == edition_id, set()),
        ("sync_operations", SyncOperation, SyncOperation.round_id.in_(rids), set()),
        ("audit_log", AuditLog, AuditLog.edition_id == edition_id, set()),
    ]
    path = export_tables(db, tables)
    audit(db, p.user_id, "EXPORT", "edition", edition_id, edition_id=edition_id)
    db.commit()

    def chunks():
        try:
            with open(path, "rb") as fh:
                while chunk := fh.read(256 * 1024):
                    yield chunk
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    return StreamingResponse(chunks(), media_type=XLSX, headers={
        "Content-Disposition": f'attachment; filename="laksh-season{ed.season_no}-export.xlsx"'})
