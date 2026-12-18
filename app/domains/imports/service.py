"""Excel imports: participants (F4) and session results (F9, W3).

Flow: validate file -> parse (openpyxl read-only, from memory) -> store original in Supabase (storage down ->
503, nothing created; PENDING_ARCHIVE is NOT implemented, decision D14) -> batch + rows (preview) ->
optional column mapping -> commit (chunks of 500, one transaction) -> optional revert (restoring versions).
"""
from __future__ import annotations

import hashlib
import secrets
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.errors import AppError, not_found
from app.domains.files.service import store_upload
from app.excel.mapping import auto_map_participants, auto_map_results, header_key, task_refs
from app.excel.parser import (
    Sheet, cell_str, dates_in, find_participant_header, find_result_header, open_workbook, parse_cell, parse_date,
)
from app.excel.remarks_parser import load_aliases, parse_remarks, task_hint_index
from app.models import (
    College, CollegeAlias, Edition, Enrollment, File, GradeScale, ImportBatch, ImportMappingProfile, ImportRow,
    Participant, PenaltyEvent, PenaltyEventRevision, ResultCell, Round, RoundParticipant, ScoringProfile,
    SessionEntry, Task, TaskCategoryRule, TaskResultVersion, TestSession, University, User, Venue,
)
from app.models.base import utcnow
from app.services.audit import audit
from app.services.common import bump_data, clean_name, dec_out, lock_round, norm
from app.services.seed import category_for
from app.services.storage.storage_factory import storage_call
from app.validators.files import validate_xlsx

CHUNK = 500
GENDERS = {"M": "M", "MALE": "M", "BOY": "M", "MAN": "M", "BOYS": "M", "F": "F", "FEMALE": "F", "GIRL": "F",
           "WOMAN": "F", "GIRLS": "F", "W": "F"}
COMMITTABLE = ("OK", "WARNING")


def msg(level: str, code: str, text: str, **extra) -> dict:
    return {"level": level, "code": code, "message": text, **extra}


def _status_of(messages: list[dict]) -> str:
    if any(m["level"] == "ERROR" for m in messages):
        return "ERROR"
    if any(m["level"] == "WARNING" for m in messages):
        return "WARNING"
    return "OK"


# --------------------------------------------------------------------------------------- lookups
def resolve_college(db: Session, text: str) -> College | None:
    try:
        from app.domains.colleges.service import resolve_college as _rc  # fork B1, single source of truth
    except ImportError:
        _rc = None
    if _rc is not None:
        return _rc(db, text)
    key = norm(text)
    if not key:
        return None
    c = db.scalar(select(College).where(College.name_norm == key, College.deleted_at.is_(None)))
    if c:
        return c
    alias = db.scalar(select(CollegeAlias).where(CollegeAlias.alias_norm == key))
    if alias:
        return db.get(College, alias.college_id)
    return db.scalar(select(College).where(func.upper(College.short_code) == key, College.deleted_at.is_(None)))


def batch_out(db: Session, b: ImportBatch) -> dict:
    f = db.get(File, b.file_id)
    creator = db.get(User, b.created_by)
    return {
        "id": b.id, "edition_id": b.edition_id, "round_id": b.round_id, "session_id": b.session_id, "kind": b.kind,
        "file_id": b.file_id, "file_name": f.original_name if f else None, "file_sha256": f.sha256 if f else None,
        "status": b.status, "counts": b.counts or {}, "duplicate_of_batch_id": b.duplicate_of_batch_id,
        "template_version": b.template_version, "mapping_profile_id": b.mapping_profile_id,
        "created_by": b.created_by, "created_by_name": creator.full_name if creator else None,
        "created_at": b.created_at, "committed_by": b.committed_by, "committed_at": b.committed_at,
        "reverted_by": b.reverted_by, "reverted_at": b.reverted_at, "revert_reason": b.revert_reason,
    }


def row_out(r: ImportRow) -> dict:
    return {"id": r.id, "row_no": r.row_no, "status": r.status, "payload": r.payload, "messages": r.messages or [],
            "matched_enrollment_id": r.matched_enrollment_id}


def get_batch(db: Session, batch_id: int) -> ImportBatch:
    b = db.get(ImportBatch, batch_id)
    if b is None:
        raise not_found("Import batch")
    return b


def check_batch_access(p: Principal, b: ImportBatch) -> None:
    if b.kind == "PARTICIPANTS" or b.kind == "COLLEGES":
        p.check("participants.manage", edition_id=b.edition_id)
    else:
        p.check("results.import", edition_id=b.edition_id, round_id=b.round_id, session_id=b.session_id)


def _precheck_file(data: bytes, filename: str) -> None:
    if not filename.lower().endswith(".xlsx"):
        raise AppError("UNSUPPORTED_FILE_TYPE", "Only .xlsx Excel files are accepted")
    if len(data) > get_settings().MAX_EXCEL_BYTES:
        raise AppError("FILE_TOO_LARGE", "Excel files are limited to 5 MB")
    validate_xlsx(data)


def _duplicate_batch(db: Session, edition_id: int, kind: str, sha: str, exclude: int | None = None) -> ImportBatch | None:
    stmt = (select(ImportBatch).join(File, File.id == ImportBatch.file_id)
            .where(ImportBatch.edition_id == edition_id, ImportBatch.kind == kind, File.sha256 == sha,
                   ImportBatch.status.in_(("COMMITTED", "PARTIAL")))
            .order_by(ImportBatch.id.desc()))
    if exclude:
        stmt = stmt.where(ImportBatch.id != exclude)
    return db.scalars(stmt).first()


def _save_rows(db: Session, batch: ImportBatch, rows: list[dict]) -> None:
    existing = {r.row_no: r for r in db.scalars(select(ImportRow).where(ImportRow.batch_id == batch.id))}
    seen = set()
    for i, r in enumerate(rows):
        seen.add(r["row_no"])
        row = existing.get(r["row_no"])
        if row is None:
            db.add(ImportRow(batch_id=batch.id, row_no=r["row_no"], payload=r["payload"], status=r["status"],
                             messages=r["messages"], matched_enrollment_id=r.get("enrollment_id")))
        else:
            row.payload, row.status, row.messages = r["payload"], r["status"], r["messages"]
            row.matched_enrollment_id = r.get("enrollment_id")
        if i % CHUNK == CHUNK - 1:
            db.flush()
    for no, row in existing.items():
        if no not in seen:
            row.status = "SKIPPED"
            row.messages = [msg("INFO", "NOT_PRESENT", "Row no longer present after re-mapping")]
    db.flush()


def _create_batch(db: Session, p: Principal, *, kind: str, edition_id: int, round_id: int | None,
                  session_id: int | None, data: bytes, filename: str, rows: list[dict], counts: dict,
                  template_version: str | None = None, mapping_profile_id: int | None = None) -> ImportBatch:
    sha = hashlib.sha256(data).hexdigest()
    f, warnings = store_upload(db, p, data=data, original_name=filename, kind="EXCEL", edition_id=edition_id,
                               round_id=round_id, session_id=session_id, commit=False)
    try:
        dup = _duplicate_batch(db, edition_id, kind, sha)
        counts = dict(counts)
        counts.setdefault("warnings", [])
        counts["warnings"] = list(counts["warnings"]) + warnings
        if dup:
            counts["warnings"].append(msg("WARNING", "DUPLICATE_FILE_WARNING",
                                          f"This file was already committed in import #{dup.id}",
                                          duplicate_of_batch_id=dup.id))
        b = ImportBatch(edition_id=edition_id, round_id=round_id, session_id=session_id, kind=kind, file_id=f.id,
                        template_version=template_version, mapping_profile_id=mapping_profile_id, status="VALIDATED",
                        counts=counts, duplicate_of_batch_id=dup.id if dup else None, created_by=p.user_id)
        db.add(b)
        db.flush()
        _save_rows(db, b, rows)
        audit(db, p.user_id, "IMPORT_UPLOAD", "import_batch", b.id,
              after={"kind": kind, "file_id": f.id, "counts": {k: v for k, v in counts.items()
                                                                if isinstance(v, int)}},
              edition_id=edition_id)
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage_call("delete", f.storage_key)
        except Exception:  # noqa: BLE001
            pass
        raise
    return b


def _tally(rows: list[dict]) -> dict:
    return {"total": len(rows), "ok": sum(r["status"] == "OK" for r in rows),
            "warning": sum(r["status"] == "WARNING" for r in rows), "error": sum(r["status"] == "ERROR" for r in rows)}


# ================================================================================ participants (F4)
def parse_participants(db: Session, edition: Edition, sheet: Sheet) -> tuple[list[dict], dict]:
    hdr = find_participant_header(sheet.rows)
    if hdr is None:
        raise AppError("FILE_CONTENT_INVALID", "Could not find a header row with Name and Gender/College columns")
    cols = auto_map_participants(sheet.rows[hdr])
    missing = [c for c in ("name", "gender", "college") if c not in cols]
    if missing:
        raise AppError("FILE_CONTENT_INVALID", f"Missing required column(s): {', '.join(missing)}",
                       {"header_row": hdr + 1, "found": list(cols)})
    existing = {}
    for e, pt in db.execute(select(Enrollment, Participant).join(Participant, Participant.id == Enrollment.participant_id)
                            .where(Enrollment.edition_id == edition.id)):
        existing[(pt.name_norm, e.college_id, pt.gender)] = e.id
    reg_taken = set(db.scalars(select(Enrollment.registration_no).where(Enrollment.edition_id == edition.id)))
    college_cache: dict[str, College | None] = {}
    uni_cache: dict[int, bool] = {}
    seen_people: dict[tuple, int] = {}
    seen_regs: dict[str, int] = {}
    rows: list[dict] = []

    def get(row, key):
        i = cols.get(key)
        return cell_str(row[i]) if i is not None and i < len(row) else ""

    for idx in range(hdr + 1, len(sheet.rows)):
        row = sheet.rows[idx]
        name = clean_name(get(row, "name"))
        gender_raw, college_raw = get(row, "gender"), get(row, "college")
        if not name and not gender_raw and not college_raw:
            continue
        m: list[dict] = []
        row_no = idx + 1
        if not 2 <= len(name) <= 120:
            m.append(msg("ERROR", "INVALID_NAME", "Name must be 2-120 characters"))
        gender = GENDERS.get(norm(gender_raw))
        if gender is None:
            m.append(msg("ERROR", "INVALID_GENDER", f"Gender '{gender_raw}' not recognised (use M/F)"))
        ck = norm(college_raw)
        if ck not in college_cache:
            college_cache[ck] = resolve_college(db, college_raw) if ck else None
        college = college_cache[ck]
        category_id = None
        if college is None:
            m.append(msg("ERROR", "UNMATCHED_COLLEGE", f"Unmatched college: '{college_raw}'", college_text=college_raw))
        elif gender:
            if college.university_id not in uni_cache:
                u = db.get(University, college.university_id)
                uni_cache[college.university_id] = bool(u and u.is_ksv)
            cat = category_for(db, edition.id, gender, uni_cache[college.university_id])
            if cat is None:
                m.append(msg("ERROR", "NO_CATEGORY", "Edition has no matching category"))
            else:
                category_id = cat.id
        reg = get(row, "reg_no").upper() or None
        if reg:
            if reg in reg_taken:
                m.append(msg("ERROR", "DUPLICATE_REG_NO", f"Registration no {reg} already exists"))
            elif reg in seen_regs:
                m.append(msg("ERROR", "DUPLICATE_REG_NO", f"Registration no {reg} repeats row {seen_regs[reg]}"))
            else:
                seen_regs[reg] = row_no
        dup_of = None
        if college and gender and name:
            key = (norm(name), college.id, gender)
            if key in existing:
                dup_of = existing[key]
                m.append(msg("WARNING", "DUPLICATE_PARTICIPANT",
                             "Same name, college and gender already registered; confirm it is a different person",
                             enrollment_id=dup_of))
            elif key in seen_people:
                m.append(msg("WARNING", "DUPLICATE_PARTICIPANT",
                             f"Same person as row {seen_people[key]}; confirm it is a different person"))
                dup_of = -seen_people[key]
            else:
                seen_people[key] = row_no
        dob_raw = get(row, "dob")
        dob = parse_date(dob_raw) if dob_raw else None
        if dob_raw and dob is None:
            m.append(msg("WARNING", "INVALID_DOB", f"Date of birth '{dob_raw}' ignored"))
        email = get(row, "email") or None
        if email and ("@" not in email or " " in email or len(email) > 190):
            m.append(msg("WARNING", "INVALID_EMAIL", f"Email '{email}' ignored"))
            email = None
        phone = get(row, "phone") or None
        if phone and len(phone) > 32:
            m.append(msg("WARNING", "INVALID_PHONE", "Phone number ignored"))
            phone = None
        rows.append({
            "row_no": row_no, "status": _status_of(m), "messages": m,
            "payload": {"full_name": name, "gender": gender, "college_text": college_raw,
                        "college_id": college.id if college else None,
                        "college_name": college.name if college else None, "category_id": category_id,
                        "reg_no": reg, "dob": dob.isoformat() if dob else None, "phone": phone, "email": email,
                        "duplicate": dup_of is not None, "duplicate_of_enrollment_id": dup_of if dup_of and dup_of > 0
                        else None},
        })
    counts = {**_tally(rows), "header_row": hdr + 1, "columns": {k: cell_str(sheet.rows[hdr][v]) for k, v in cols.items()},
              "duplicates": sum(1 for r in rows if r["payload"]["duplicate"]), "warnings": []}
    return rows, counts


def upload_participants(db: Session, p: Principal, edition_id: int, data: bytes, filename: str) -> ImportBatch:
    p.check("participants.manage", edition_id=edition_id)
    edition = db.get(Edition, edition_id)
    if edition is None:
        raise not_found("Edition")
    if edition.status == "ARCHIVED":
        raise AppError("INVALID_STATE", "Edition is archived")
    _precheck_file(data, filename)
    sheet = open_workbook(data)
    rows, counts = parse_participants(db, edition, sheet)
    if not rows:
        raise AppError("FILE_CONTENT_INVALID", "No participant rows found under the header")
    return _create_batch(db, p, kind="PARTICIPANTS", edition_id=edition_id, round_id=None, session_id=None,
                         data=data, filename=filename, rows=rows, counts=counts)


def _next_reg_numbers(db: Session, edition: Edition):
    prefix = f"{edition.reg_prefix}-"
    nums = []
    for reg in db.scalars(select(Enrollment.registration_no).where(Enrollment.edition_id == edition.id,
                                                                   Enrollment.registration_no.like(prefix + "%"))):
        tail = reg[len(prefix):]
        if tail.isdigit():
            nums.append(int(tail))
    n = max(nums, default=0)
    taken = set(db.scalars(select(Enrollment.registration_no).where(Enrollment.edition_id == edition.id)))
    while True:
        n += 1
        reg = f"{prefix}{n:04d}"
        if reg not in taken:
            yield reg


def commit_participants(db: Session, p: Principal, b: ImportBatch, *, skip_rows: set[int],
                        confirm_rows: set[int], confirm_duplicate: bool) -> dict:
    edition = db.get(Edition, b.edition_id)
    first_round = db.scalars(select(Round).where(Round.edition_id == edition.id).order_by(Round.seq)).first()
    seed_round = first_round if first_round and first_round.status in ("DRAFT", "OPEN") else None
    regs = _next_reg_numbers(db, edition)
    rows = list(db.scalars(select(ImportRow).where(ImportRow.batch_id == b.id).order_by(ImportRow.row_no)))
    committed = skipped = 0
    for i, row in enumerate(rows):
        pl = row.payload
        if row.status not in COMMITTABLE or row.row_no in skip_rows or (pl.get("duplicate") and row.row_no not in confirm_rows):
            if row.status in COMMITTABLE:
                row.status = "SKIPPED"
            skipped += 1
            continue
        reg = pl.get("reg_no")
        if reg and db.scalar(select(Enrollment.id).where(Enrollment.edition_id == edition.id,
                                                          Enrollment.registration_no == reg)):
            row.status = "ERROR"
            row.messages = (row.messages or []) + [msg("ERROR", "DUPLICATE_REG_NO", "Registration no taken meanwhile")]
            skipped += 1
            continue
        pt = Participant(full_name=pl["full_name"], name_norm=norm(pl["full_name"]), gender=pl["gender"],
                         dob=parse_date(pl["dob"]) if pl.get("dob") else None, phone=pl.get("phone"),
                         email=pl.get("email"), created_by=p.user_id)
        db.add(pt)
        db.flush()
        e = Enrollment(edition_id=edition.id, participant_id=pt.id, college_id=pl["college_id"],
                       category_id=pl["category_id"], registration_no=reg or next(regs),
                       qr_token=secrets.token_urlsafe(16)[:22], status="REGISTERED", created_by=p.user_id)
        db.add(e)
        db.flush()
        if seed_round:
            db.add(RoundParticipant(round_id=seed_round.id, enrollment_id=e.id, status="ELIGIBLE", source="SEED",
                                    created_by=p.user_id))
        row.status = "COMMITTED"
        row.matched_enrollment_id = e.id
        committed += 1
        if i % CHUNK == CHUNK - 1:
            db.flush()
    if seed_round and committed:
        bump_data(db, seed_round, p.user_id, "participants imported")
    return {"committed": committed, "skipped": skipped}


# =================================================================================== results (F9)
class ResultContext:
    def __init__(self, db: Session, session: TestSession):
        self.session = session
        self.round = db.get(Round, session.round_id)
        self.edition = db.get(Edition, self.round.edition_id)
        self.venue = db.get(Venue, session.venue_id)
        self.tasks = list(db.scalars(select(Task).where(Task.round_id == self.round.id).order_by(Task.sort_order, Task.id)))
        self.task_by_id = {t.id: t for t in self.tasks}
        self.refs = task_refs(self.tasks)
        self.grades: dict[int, list[str]] = {}
        for g in db.scalars(select(GradeScale).where(GradeScale.task_id.in_([t.id for t in self.tasks]))
                            .order_by(GradeScale.ordinal)):
            self.grades.setdefault(g.task_id, []).append(g.grade)
        self.cat_rules = {(r.task_id, r.category_id): r for r in db.scalars(
            select(TaskCategoryRule).where(TaskCategoryRule.task_id.in_([t.id for t in self.tasks])))}
        prof = db.scalars(select(ScoringProfile).where(ScoringProfile.round_id == self.round.id)
                          .order_by(ScoringProfile.version.desc())).first()
        self.profile = prof
        ids = list(prof.ranking_task_ids or []) if prof else []
        self.ranking_ids = [i for i in ids if i in self.task_by_id] or [t.id for t in self.tasks if t.counts_toward_rank]
        self.entries: dict[int, dict] = {}
        q = (select(SessionEntry.enrollment_id, Enrollment.registration_no, Enrollment.category_id, Enrollment.status,
                    Participant.full_name, Participant.name_norm, College.id, College.name_norm, College.short_code)
             .join(Enrollment, Enrollment.id == SessionEntry.enrollment_id)
             .join(Participant, Participant.id == Enrollment.participant_id)
             .join(College, College.id == Enrollment.college_id)
             .where(SessionEntry.session_id == session.id))
        for eid, reg, cat, st, fname, nnorm, cid, cnorm, ccode in db.execute(q):
            aliases = {a for a in db.scalars(select(CollegeAlias.alias_norm).where(CollegeAlias.college_id == cid))}
            self.entries[eid] = {"reg": (reg or "").upper(), "category_id": cat, "status": st, "name": fname,
                                 "name_norm": nnorm, "college_keys": {cnorm, norm(ccode or "")} | aliases}
        self.by_reg = {v["reg"]: k for k, v in self.entries.items() if v["reg"]}
        self.current: dict[tuple[int, int], dict] = {}
        q = (select(ResultCell, TaskResultVersion)
             .outerjoin(TaskResultVersion, TaskResultVersion.id == ResultCell.current_version_id)
             .where(ResultCell.round_id == self.round.id, ResultCell.attempt_no == 1,
                    ResultCell.enrollment_id.in_(list(self.entries) or [-1])))
        for cell, ver in db.execute(q):
            self.current[(cell.task_id, cell.enrollment_id)] = {
                "cell_id": cell.id, "version_no": cell.current_version_no,
                "value": dec_out(ver.value_num) if ver else None, "grade": ver.value_grade if ver else None,
                "status": ver.status if ver else None}
        self.aliases = load_aliases(db, self.edition.id)
        self.hints = task_hint_index(self.tasks)
        self.all_venues = {norm(v.name) for v in db.scalars(select(Venue))}


def _match_row(ctx: ResultContext, ident: dict, m: list[dict]) -> int | None:
    eid_raw = ident.get("enrollment_id")
    if eid_raw:
        try:
            eid = int(float(eid_raw))
        except ValueError:
            eid = None
        if eid in ctx.entries:
            return eid
        m.append(msg("ERROR", "NOT_IN_SESSION", f"Enrollment id {eid_raw} is not assigned to this session"))
        return None
    reg = (ident.get("reg_no") or "").upper()
    if reg:
        if reg in ctx.by_reg:
            return ctx.by_reg[reg]
        m.append(msg("ERROR", "NOT_IN_SESSION", f"Registration no {reg} is not assigned to this session"))
        return None
    name = norm(ident.get("name"))
    if not name:
        return None
    cands = [k for k, v in ctx.entries.items() if v["name_norm"] == name]
    college = norm(ident.get("college"))
    if len(cands) > 1 and college:
        cands = [k for k in cands if college in ctx.entries[k]["college_keys"]]
    if len(cands) == 1:
        m.append(msg("WARNING", "MATCHED_BY_NAME", f"Matched by name to {ctx.entries[cands[0]]['reg']}; confirm"))
        return cands[0]
    if not cands:
        m.append(msg("ERROR", "NOT_IN_SESSION", f"'{ident.get('name')}' is not assigned to this session"))
    else:
        m.append(msg("ERROR", "AMBIGUOUS_NAME", f"'{ident.get('name')}' matches {len(cands)} participants; add Reg No"))
    return None


def parse_results(db: Session, ctx: ResultContext, sheet: Sheet, override: dict | None = None) -> tuple[list[dict], dict]:
    meta = sheet.meta
    batch_warnings: list[dict] = []
    if meta.get("template_version"):
        if meta.get("session_id") and str(meta.get("session_id")) != str(ctx.session.id):
            raise AppError("FILE_CONTENT_INVALID", "This template belongs to a different session",
                           {"template_session_id": meta.get("session_id")})
        hdr = int(meta.get("header_row") or 0) - 1 if meta.get("header_row") else find_result_header(sheet.rows, ctx.refs)
    else:
        hdr = find_result_header(sheet.rows, ctx.refs)
    if hdr is None or hdr < 0 or hdr >= len(sheet.rows):
        raise AppError("FILE_CONTENT_INVALID", "Could not find the column header row (needs a Name or Reg No column)")
    merged_override = {**{k: v for k, v in sheet.meta_tasks.items() if v in ctx.task_by_id}, **(override or {})}
    cols = auto_map_results(list(sheet.rows[hdr]), ctx.refs, merged_override)
    by_target: dict[str, int] = {}
    for c in cols:
        if c.target and c.target != "task" and c.target != "ignore":
            by_target.setdefault(c.target, c.col)
    if not ({"name", "reg_no", "enrollment_id"} & set(by_target)):
        raise AppError("FILE_CONTENT_INVALID", "No Name, Reg No or id column found in the header row",
                       {"header_row": hdr + 1})
    task_cols = [c for c in cols if c.target == "task" and c.task_id]
    unmapped = [c.header for c in cols if c.target is None]
    for c in cols:
        if c.note and c.target == "task":
            batch_warnings.append(msg("WARNING", "MAPPED_BY_POSITION", f"Column '{c.header}': {c.note}"))
    # header block checks (venue/date)
    header_lines = [" ".join(cell_str(v) for v in r if v is not None and cell_str(v)) for r in sheet.rows[:hdr]]
    header_lines = [h for h in header_lines if h]
    block = norm(" ".join(header_lines))
    my_venue = norm(ctx.venue.name) if ctx.venue else ""
    other = [v for v in ctx.all_venues if v and v != my_venue and v in block]
    if other and my_venue not in block:
        batch_warnings.append(msg("WARNING", "VENUE_MISMATCH", f"Sheet header mentions {', '.join(other)}, "
                                  f"session venue is {ctx.venue.name}"))
    ds = dates_in(" ".join(header_lines))
    if ds and ctx.session.session_date not in ds:
        batch_warnings.append(msg("WARNING", "DATE_MISMATCH", f"Sheet date {ds[0].isoformat()} differs from session "
                                  f"date {ctx.session.session_date.isoformat()}"))
    all_seconds = bool(ctx.ranking_ids) and all(ctx.task_by_id[i].unit == "SECONDS" for i in ctx.ranking_ids)
    rows: list[dict] = []
    seen: dict[int, int] = {}
    n_values = n_unchanged = n_pen = n_unknown = 0

    def cellv(row, col):
        return cell_str(row[col]) if col is not None and col < len(row) else ""

    for idx in range(hdr + 1, len(sheet.rows)):
        row = sheet.rows[idx]
        ident = {k: cellv(row, by_target.get(k)) for k in ("enrollment_id", "reg_no", "name", "college")}
        if not any(ident.values()):
            continue
        m: list[dict] = []
        row_no = idx + 1
        eid = _match_row(ctx, ident, m)
        if eid is not None:
            if eid in seen:
                m.append(msg("ERROR", "DUPLICATE_ROW", f"Participant already appears in row {seen[eid]}"))
            else:
                seen[eid] = row_no
            st = ctx.entries[eid]["status"]
            if st in ("WITHDRAWN", "DISQUALIFIED"):
                m.append(msg("ERROR", "NOT_ELIGIBLE", f"Participant is {st}"))
        cat_id = ctx.entries[eid]["category_id"] if eid in ctx.entries else None
        values: dict[str, Any] = {}
        ok_secs: dict[int, Decimal] = {}
        for c in task_cols:
            t = ctx.task_by_id[c.task_id]
            raw = cellv(row, c.col)
            if not raw:
                continue
            try:
                pv = parse_cell(t.measure, t.unit, raw, ctx.grades.get(t.id, []))
            except AppError as e:
                m.append(msg("ERROR", e.code, f"{t.name}: {e.message}", task_id=t.id))
                continue
            if pv.value_num is not None:
                rule = ctx.cat_rules.get((t.id, cat_id))
                lo = rule.min_valid if rule and rule.min_valid is not None else t.min_valid
                hi = rule.max_valid if rule and rule.max_valid is not None else t.max_valid
                if (lo is not None and pv.value_num < lo) or (hi is not None and pv.value_num > hi):
                    m.append(msg("ERROR", "VALUE_OUT_OF_RANGE", f"{t.name}: {dec_out(pv.value_num)} outside "
                                 f"{dec_out(lo)}-{dec_out(hi)}", task_id=t.id))
                    continue
                if rule and ((rule.min_standard is not None and pv.value_num < rule.min_standard)
                             or (rule.max_standard is not None and pv.value_num > rule.max_standard)):
                    m.append(msg("WARNING", "OUTSIDE_STANDARD", f"{t.name}: outside the category standard",
                                 task_id=t.id))
                if pv.status == "OK" and t.unit == "SECONDS":
                    ok_secs[t.id] = pv.value_num
            cur = ctx.current.get((t.id, eid)) if eid else None
            unchanged = bool(cur and cur["status"] == pv.status and cur["value"] == dec_out(pv.value_num)
                             and cur["grade"] == pv.value_grade)
            n_values += 1
            n_unchanged += unchanged
            values[str(t.id)] = {"raw": raw, "value": dec_out(pv.value_num), "grade": pv.value_grade,
                                 "status": pv.status, "unit": t.unit,
                                 "old_value": cur["value"] if cur else None, "old_grade": cur["grade"] if cur else None,
                                 "old_status": cur["status"] if cur else None,
                                 "old_version_no": cur["version_no"] if cur else 0, "unchanged": unchanged}
        total_raw = cellv(row, by_target.get("total"))
        total_printed = total_computed = None
        mismatch = False
        if total_raw:
            try:
                tp = parse_cell("TIME" if all_seconds else "POINTS", "SECONDS" if all_seconds else "POINTS",
                                total_raw, [])
                total_printed = tp.value_num
            except AppError:
                m.append(msg("WARNING", "TOTAL_UNREADABLE", f"Printed total '{total_raw}' could not be read"))
        if all_seconds and all(i in ok_secs for i in ctx.ranking_ids):
            total_computed = sum((ok_secs[i] for i in ctx.ranking_ids), Decimal("0"))
            if total_printed is not None and abs(total_printed - total_computed) > Decimal("0.005"):
                mismatch = True
                m.append(msg("WARNING", "TOTAL_MISMATCH", f"Printed total {dec_out(total_printed)} differs from the "
                             f"computed raw sum {dec_out(total_computed)}"))
        remarks = cellv(row, by_target.get("remarks"))
        parsed, unknown = parse_remarks(remarks, ctx.aliases, ctx.hints) if remarks else ([], [])
        for pp in parsed:
            if pp["task_id"] is not None and pp["task_id"] not in ctx.task_by_id:
                pp["task_id"] = None
        if unknown:
            m.append(msg("WARNING", "UNKNOWN_REMARK", "Remark text not recognised: " + "; ".join(unknown)
                         + " (add a penalty alias or handle in review)"))
        n_pen += len(parsed)
        n_unknown += len(unknown)
        rows.append({
            "row_no": row_no, "status": _status_of(m), "messages": m, "enrollment_id": eid,
            "payload": {"enrollment_id": eid, "name": ctx.entries[eid]["name"] if eid in ctx.entries else ident["name"],
                        "reg_no": ctx.entries[eid]["reg"] if eid in ctx.entries else ident["reg_no"],
                        "category_id": cat_id, "identity": ident, "values": values,
                        "total_printed": dec_out(total_printed), "total_computed": dec_out(total_computed),
                        "total_mismatch": mismatch, "remarks_text": remarks or None, "parsed_penalties": parsed,
                        "unknown_remarks": unknown},
        })
    counts = {**_tally(rows), "values": n_values, "unchanged_values": n_unchanged, "penalties": n_pen,
              "unknown_remarks": n_unknown, "header_row": hdr + 1, "header_lines": header_lines[:8],
              "columns": [c.as_dict() for c in cols], "unmapped_columns": unmapped, "warnings": batch_warnings,
              "missing_in_file": sorted(set(ctx.entries) - set(seen))}
    return rows, counts


def _session_for_import(db: Session, p: Principal, session_id: int) -> ResultContext:
    s = db.get(TestSession, session_id)
    if s is None:
        raise not_found("Session")
    ctx = ResultContext(db, s)
    p.check("results.import", edition_id=ctx.edition.id, round_id=ctx.round.id, session_id=s.id)
    if ctx.round.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked; results cannot be imported")
    if ctx.round.status == "DRAFT":
        raise AppError("ROUND_NOT_OPEN", "Round is not open yet")
    return ctx


def upload_results(db: Session, p: Principal, session_id: int, data: bytes, filename: str,
                   mapping_profile_id: int | None = None) -> ImportBatch:
    ctx = _session_for_import(db, p, session_id)
    _precheck_file(data, filename)
    sheet = open_workbook(data)
    override = None
    if mapping_profile_id:
        prof = db.get(ImportMappingProfile, mapping_profile_id)
        if prof is None or prof.edition_id != ctx.edition.id or prof.kind != "RESULTS":
            raise AppError("VALIDATION_FAILED", "Unknown mapping profile")
        override = prof.mapping
    rows, counts = parse_results(db, ctx, sheet, override)
    if not rows:
        raise AppError("FILE_CONTENT_INVALID", "No participant rows found under the header")
    return _create_batch(db, p, kind="RESULTS", edition_id=ctx.edition.id, round_id=ctx.round.id,
                         session_id=session_id, data=data, filename=filename, rows=rows, counts=counts,
                         template_version=sheet.meta.get("template_version") or None,
                         mapping_profile_id=mapping_profile_id)


def apply_mapping(db: Session, p: Principal, b: ImportBatch, mapping: dict, save_as: str | None) -> ImportBatch:
    if b.kind != "RESULTS":
        raise AppError("BUSINESS_RULE", "Column mapping applies to result imports only")
    if b.status != "VALIDATED":
        raise AppError("INVALID_STATE", f"Batch is {b.status}")
    allowed = {"ignore", "name", "reg_no", "remarks", "total", "college", "sr_no", "enrollment_id", "category", "gender"}
    for k, v in mapping.items():
        if not (isinstance(v, int) or (isinstance(v, str) and (v.isdigit() or v in allowed))):
            raise AppError("VALIDATION_FAILED", f"Invalid mapping target for '{k}'")
    ctx = _session_for_import(db, p, b.session_id)
    f = db.get(File, b.file_id)
    data = storage_call("download", f.storage_key)
    sheet = open_workbook(data)
    rows, counts = parse_results(db, ctx, sheet, mapping)
    old_warn = [w for w in (b.counts or {}).get("warnings", []) if w.get("code") in ("DUPLICATE_FILE_WARNING",)]
    counts["warnings"] = old_warn + counts["warnings"]
    counts["mapping"] = mapping
    _save_rows(db, b, rows)
    b.counts = counts
    if save_as:
        name = save_as.strip()[:120]
        prof = db.scalar(select(ImportMappingProfile).where(ImportMappingProfile.edition_id == b.edition_id,
                                                            ImportMappingProfile.name == name))
        clean = {header_key(k): (int(v) if isinstance(v, str) and v.isdigit() else v) for k, v in mapping.items()}
        if prof is None:
            prof = ImportMappingProfile(edition_id=b.edition_id, name=name, kind="RESULTS", mapping=clean,
                                        created_by=p.user_id)
            db.add(prof)
        else:
            prof.mapping = clean
        db.flush()
        b.mapping_profile_id = prof.id
    audit(db, p.user_id, "IMPORT_MAPPING", "import_batch", b.id, after={"mapping": mapping, "save_as": save_as},
          edition_id=b.edition_id)
    db.commit()
    return b


def _entry_service():
    try:
        from app.domains.entry import service as es  # fork B3
    except ImportError:
        raise AppError("INTERNAL_ERROR", "Result entry service is not available", status=500) from None
    return es


def commit_results(db: Session, p: Principal, b: ImportBatch, *, skip_rows: set[int], reason: str | None) -> dict:
    counts = b.counts or {}
    if counts.get("unmapped_columns"):
        raise AppError("IMPORT_HAS_ERRORS", "Map or ignore every column before committing",
                       {"unmapped_columns": counts["unmapped_columns"]})
    r = lock_round(db, b.round_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked")
    if r.status == "DRAFT":
        raise AppError("ROUND_NOT_OPEN", "Round is not open")
    if r.status != "OPEN":
        p.check("results.correct", edition_id=b.edition_id, round_id=b.round_id, session_id=b.session_id)
        if not reason or len(reason.strip()) < 3:
            raise AppError("VALIDATION_FAILED", "Entry is closed: a reason is required for imported corrections")
    change_kind = "IMPORT"
    es = _entry_service()
    tasks = {t.id: t for t in db.scalars(select(Task).where(Task.round_id == r.id))}
    rows = list(db.scalars(select(ImportRow).where(ImportRow.batch_id == b.id).order_by(ImportRow.row_no)))
    committed = skipped = n_values = n_pen = 0
    for i, row in enumerate(rows):
        if row.status not in COMMITTABLE or row.row_no in skip_rows:
            if row.status in COMMITTABLE:
                row.status = "SKIPPED"
            skipped += 1
            continue
        pl = row.payload
        eid = pl.get("enrollment_id")
        for tid, v in (pl.get("values") or {}).items():
            if v.get("unchanged"):
                continue
            t = tasks.get(int(tid))
            if t is None:
                continue
            es.write_result(db, round=r, task=t, enrollment_id=eid, attempt_no=1, session_id=b.session_id,
                            value_num=Decimal(v["value"]) if v.get("value") is not None else None,
                            value_grade=v.get("grade"), status=v["status"], change_kind=change_kind, source="EXCEL",
                            actor_id=p.user_id, reason=reason, import_batch_id=b.id, expected_version_no=None)
            n_values += 1
        for pp in pl.get("parsed_penalties") or []:
            es.penalty_action(db, round=r, event_id=None, enrollment_id=eid, task_id=pp.get("task_id"),
                              action="PROPOSE", penalty_type_id=pp["penalty_type_id"], count=pp.get("count", 1),
                              value_override=None, source="EXCEL_PARSED", source_text=pp.get("source_text"),
                              reason=None, actor_id=p.user_id, expected_revision_no=None, import_batch_id=b.id)
            n_pen += 1
        row.status = "COMMITTED"
        committed += 1
        if i % CHUNK == CHUNK - 1:
            db.flush()
    if n_values or n_pen:
        bump_data(db, r, p.user_id, f"import #{b.id} committed")
    return {"committed": committed, "skipped": skipped, "values_written": n_values, "penalties_proposed": n_pen}


def commit_batch(db: Session, p: Principal, b: ImportBatch, *, confirm_duplicate: bool, skip_rows: list[int],
                 confirm_rows: list[int], reason: str | None) -> ImportBatch:
    check_batch_access(p, b)
    if b.status != "VALIDATED":
        raise AppError("INVALID_STATE", f"Batch is {b.status}; only validated batches can be committed")
    f = db.get(File, b.file_id)
    dup = _duplicate_batch(db, b.edition_id, b.kind, f.sha256, exclude=b.id)
    if dup and not confirm_duplicate:
        raise AppError("DUPLICATE", f"This file was already committed in import #{dup.id}; confirm to import again",
                       {"duplicate_of_batch_id": dup.id})
    if b.kind == "PARTICIPANTS":
        res = commit_participants(db, p, b, skip_rows=set(skip_rows), confirm_rows=set(confirm_rows),
                                  confirm_duplicate=confirm_duplicate)
    else:
        res = commit_results(db, p, b, skip_rows=set(skip_rows), reason=reason)
    if res["committed"] == 0:
        db.rollback()
        raise AppError("IMPORT_HAS_ERRORS", "Nothing to commit: every row has errors or was skipped")
    total = (b.counts or {}).get("total", 0)
    b.status = "COMMITTED" if res["committed"] == total else "PARTIAL"
    b.committed_by, b.committed_at = p.user_id, utcnow()
    b.counts = {**(b.counts or {}), "commit": res}
    if dup:
        b.duplicate_of_batch_id = dup.id
    audit(db, p.user_id, "IMPORT_COMMIT", "import_batch", b.id, after=res, reason=reason, edition_id=b.edition_id)
    db.commit()
    return b


def revert_batch(db: Session, p: Principal, b: ImportBatch, *, reason: str, confirm_cells: list[int]) -> dict:
    p.check("rounds.manage", edition_id=b.edition_id)
    if b.kind != "RESULTS":
        raise AppError("BUSINESS_RULE", "Participant imports cannot be reverted; withdraw participants instead")
    if b.status not in ("COMMITTED", "PARTIAL") and not (b.status == "REVERTED" and confirm_cells):
        raise AppError("INVALID_STATE", f"Batch is {b.status}")
    if not reason or len(reason.strip()) < 3:
        raise AppError("VALIDATION_FAILED", "A reason is required to revert an import")
    es = _entry_service()
    r = lock_round(db, b.round_id)
    if r.status == "LOCKED":
        raise AppError("ROUND_LOCKED", "Round is locked; reopen it first")
    confirm = set(confirm_cells)
    versions = list(db.scalars(select(TaskResultVersion).where(TaskResultVersion.import_batch_id == b.id,
                                                               TaskResultVersion.change_kind == "IMPORT")
                               .order_by(TaskResultVersion.id)))
    reverted, skipped = [], []
    tasks = {t.id: t for t in db.scalars(select(Task).where(Task.round_id == r.id))}
    for v in versions:
        cell = db.get(ResultCell, v.cell_id)
        if b.status == "REVERTED" and cell.id not in confirm:
            continue
        if cell.current_version_id != v.id and cell.id not in confirm:
            skipped.append({"cell_id": cell.id, "task_id": cell.task_id, "enrollment_id": cell.enrollment_id,
                            "attempt_no": cell.attempt_no, "current_version_no": cell.current_version_no,
                            "import_version_no": v.version_no})
            continue
        prev = db.scalars(select(TaskResultVersion).where(TaskResultVersion.cell_id == cell.id,
                                                          TaskResultVersion.version_no < v.version_no)
                          .order_by(TaskResultVersion.version_no.desc())).first()
        es.write_result(db, round=r, task=tasks[cell.task_id], enrollment_id=cell.enrollment_id,
                        attempt_no=cell.attempt_no, session_id=cell.session_id,
                        value_num=prev.value_num if prev else None, value_grade=prev.value_grade if prev else None,
                        status=prev.status if prev else "CLEARED", change_kind="IMPORT_REVERT", source="EXCEL",
                        actor_id=p.user_id, reason=reason.strip(), import_batch_id=b.id, expected_version_no=None)
        reverted.append(cell.id)
    withdrawn = 0
    if b.status != "REVERTED":
        ev_ids = set(db.scalars(select(PenaltyEventRevision.penalty_event_id).where(
            PenaltyEventRevision.import_batch_id == b.id, PenaltyEventRevision.action == "PROPOSE")))
        for ev in db.scalars(select(PenaltyEvent).where(PenaltyEvent.id.in_(ev_ids or {-1}))):
            if ev.current_status == "WITHDRAWN":
                continue
            cur = db.get(PenaltyEventRevision, ev.current_revision_id)
            es.penalty_action(db, round=r, event_id=ev.id, enrollment_id=ev.enrollment_id, task_id=ev.task_id,
                              action="WITHDRAW", penalty_type_id=cur.penalty_type_id, count=cur.count,
                              value_override=cur.value_override, source="COACH", source_text=None,
                              reason=f"import #{b.id} reverted: {reason.strip()}"[:500], actor_id=p.user_id,
                              expected_revision_no=None, import_batch_id=b.id)
            withdrawn += 1
    if reverted or withdrawn:
        bump_data(db, r, p.user_id, f"import #{b.id} reverted")
    b.status = "REVERTED"
    b.reverted_by, b.reverted_at = p.user_id, utcnow()
    b.revert_reason = reason.strip()[:500]
    res = {"reverted_cells": len(reverted), "skipped_cells": skipped, "penalties_withdrawn": withdrawn}
    b.counts = {**(b.counts or {}), "revert": {"reverted_cells": len(reverted), "skipped": len(skipped),
                                               "penalties_withdrawn": withdrawn}}
    audit(db, p.user_id, "IMPORT_REVERT", "import_batch", b.id, after=b.counts["revert"], reason=reason,
          edition_id=b.edition_id)
    db.commit()
    return res
