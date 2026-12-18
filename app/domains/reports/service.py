"""Report data builders (F16). Each returns an app.excel.writer.Report rendered to xlsx or pdf by the router.

Every measured value carries its unit; penalties are shown per unit (never summed across units). Round-based
reports state the calculation generation and say PROVISIONAL until the round is APPROVED or LOCKED.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError, not_found
from app.excel.writer import Report, Section
from app.models import (
    CalcResult, CalcTaskResult, Category, College, Edition, Enrollment, ImportBatch, ImportRow, Participant,
    PenaltyEvent, PenaltyEventRevision, PenaltyType, QualificationDecision, Ranking, Remark, RemarkRevision,
    ResultCell, Round, RoundParticipant, ScoringProfile, Task, TaskResultVersion, University, User,
)
from app.models.base import utcnow
from app.services.common import dec_out

UNIT = {"SECONDS": "s", "POINTS": "pts", "REPS": "reps", "METRES": "m", "GRADE": "grade", "PERCENT": "%"}
REPORT_TYPES = ("participants", "round-results", "penalties", "qualified", "merit", "participant-history",
                "college-summary", "task-stats", "import-errors")


def u(unit: str | None) -> str:
    return UNIT.get(unit or "", (unit or "").lower())


def with_unit(v, unit) -> str | None:
    s = dec_out(v)
    return None if s is None else f"{s} {u(unit)}"


def is_stale(r: Round) -> bool:
    return r.calc_generation != r.data_generation or r.calc_rule_version != r.rule_version


def ensure_fresh(db: Session, p: Principal, r: Round) -> Round:
    """Stale round -> recalculate first (scoring service), else 409 CALC_STALE."""
    if not is_stale(r):
        return r
    try:
        from app.domains.scoring import service as scoring  # fork B4
    except ImportError:
        scoring = None
    fn = getattr(scoring, "recalculate", None) if scoring else None
    if fn is None:
        raise AppError("CALC_STALE", "Results changed since the last calculation; recalculate first")
    p.check("results.recalculate", edition_id=r.edition_id)
    fn(db, r.id, p.user_id)  # recalculate(db, round_id, actor_id) commits
    db.commit()
    db.refresh(r)
    if is_stale(r):
        raise AppError("CALC_STALE", "Calculation could not be brought up to date")
    return r


def round_header(db: Session, r: Round) -> list[str]:
    ed = db.get(Edition, r.edition_id)
    state = "FINAL" if r.status in ("APPROVED", "LOCKED") else "PROVISIONAL"
    return [f"{ed.name} - {r.name} ({r.code})", f"Round status: {r.status}  |  {state}  |  "
            f"Calculation generation {r.calc_generation}, rule version {r.calc_rule_version}",
            f"Generated {utcnow().strftime('%Y-%m-%d %H:%M')} UTC"]


def _people(db: Session, edition_id: int) -> dict[int, dict]:
    q = (select(Enrollment, Participant, College, University)
         .join(Participant, Participant.id == Enrollment.participant_id)
         .join(College, College.id == Enrollment.college_id)
         .join(University, University.id == College.university_id)
         .where(Enrollment.edition_id == edition_id))
    out = {}
    for e, pt, c, un in db.execute(q):
        out[e.id] = {"reg": e.registration_no, "name": pt.full_name, "gender": pt.gender, "college": c.name,
                     "college_id": c.id, "university": un.name, "category_id": e.category_id, "status": e.status,
                     "phone": pt.phone, "email": pt.email, "participant_id": pt.id}
    return out


def _categories(db: Session, edition_id: int, category_id: int | None) -> list[Category]:
    stmt = select(Category).where(Category.edition_id == edition_id).order_by(Category.sort_order)
    if category_id:
        stmt = stmt.where(Category.id == category_id)
    return list(db.scalars(stmt))


def _round(db: Session, round_id: int | None) -> Round:
    if not round_id:
        raise AppError("VALIDATION_FAILED", "round_id is required for this report")
    r = db.get(Round, round_id)
    if r is None:
        raise not_found("Round")
    return r


def _profile(db: Session, r: Round) -> ScoringProfile | None:
    return db.scalars(select(ScoringProfile).where(ScoringProfile.round_id == r.id)
                      .order_by(ScoringProfile.version.desc())).first()


def _current_values(db: Session, round_id: int) -> dict[tuple[int, int], list]:
    """(enrollment_id, task_id) -> [(attempt_no, version)] current versions."""
    out: dict[tuple[int, int], list] = defaultdict(list)
    q = (select(ResultCell, TaskResultVersion).join(TaskResultVersion, TaskResultVersion.id == ResultCell.current_version_id)
         .where(ResultCell.round_id == round_id))
    for cell, v in db.execute(q):
        out[(cell.enrollment_id, cell.task_id)].append((cell.attempt_no, v))
    return out


def _fmt_version(v: TaskResultVersion | None, unit: str) -> str | None:
    if v is None:
        return None
    if v.status != "OK":
        return v.status
    if v.value_grade:
        return v.value_grade
    return with_unit(v.value_num, unit)


# ------------------------------------------------------------------------------------------ reports
def rpt_participants(db, p, edition_id, category_id=None, college_id=None, **_) -> Report:
    ed = db.get(Edition, edition_id)
    if ed is None:
        raise not_found("Edition")
    people = _people(db, edition_id)
    contact = p.allowed("participants.contact", edition_id=edition_id)
    cols = ["Reg No", "Name", "Gender", "College", "University", "Status"] + (["Phone", "Email"] if contact else [])
    sections = []
    for c in _categories(db, edition_id, category_id):
        rows = []
        for eid, x in sorted(people.items(), key=lambda kv: (kv[1]["reg"] or "")):
            if x["category_id"] != c.id or (college_id and x["college_id"] != college_id):
                continue
            row = [x["reg"], x["name"], x["gender"], x["college"], x["university"], x["status"]]
            if contact:
                row += [x["phone"], x["email"]]
            rows.append(row)
        sections.append(Section(f"{c.name} ({len(rows)})", cols, rows, [11, 26, 7, 28, 24, 12, 13, 24]))
    return Report("Participant list", [ed.name, f"Generated {utcnow():%Y-%m-%d %H:%M} UTC"], sections, "participants")


def _results_sections(db, r: Round, category_id, with_tasks: bool) -> list[Section]:
    prof = _profile(db, r)
    people = _people(db, r.edition_id)
    tasks = list(db.scalars(select(Task).where(Task.round_id == r.id).order_by(Task.sort_order, Task.id)))
    ranking_ids = [i for i in (prof.ranking_task_ids if prof else []) or []]
    rank_tasks = [t for t in tasks if t.id in ranking_ids]
    other_tasks = [t for t in tasks if t.id not in ranking_ids]
    calc = {c.enrollment_id: c for c in db.scalars(select(CalcResult).where(CalcResult.round_id == r.id))}
    ranks = {k.enrollment_id: k for k in db.scalars(select(Ranking).where(Ranking.round_id == r.id))}
    ctr = {(c.enrollment_id, c.task_id): c for c in db.scalars(select(CalcTaskResult).where(CalcTaskResult.round_id == r.id))}
    current = _current_values(db, r.id) if with_tasks else {}
    unit = calc and next(iter(calc.values())).result_unit or (prof.result_unit if prof else "SECONDS")
    show_time = unit == "SECONDS" or any(c.time_penalty_seconds for c in calc.values())
    show_pts = unit == "POINTS" or any(c.points_deduction for c in calc.values())
    show_pct = any(c.percent_reduction for c in calc.values())
    cols = ["Rank", "Reg No", "Name", "College"]
    if with_tasks:
        cols += [f"{t.name} ({u(t.unit)})" for t in rank_tasks] + [f"{t.name} ({u(t.unit)}, recorded)" for t in other_tasks]
    cols += [f"Raw total ({u(unit)})"]
    cols += ["Time penalty (s)"] if show_time else []
    cols += ["Points deduction (pts)"] if show_pts else []
    cols += ["Percent reduction (%)"] if show_pct else []
    cols += [f"Final ({u(unit)})", "Outcome", "Cut status"]
    sections = []
    for c in _categories(db, r.edition_id, category_id):
        members = [eid for eid, cr in calc.items() if cr.category_id == c.id]
        members.sort(key=lambda e: (ranks[e].rank_no if e in ranks else 10 ** 9, people.get(e, {}).get("reg") or ""))
        rows = []
        for eid in members:
            cr, rk, x = calc[eid], ranks.get(eid), people.get(eid, {})
            row = [f"{rk.rank_no}{'=' if rk.tie_group else ''}" if rk else "-", x.get("reg"), x.get("name"),
                   x.get("college")]
            if with_tasks:
                for t in rank_tasks:
                    ct = ctr.get((eid, t.id))
                    row.append(("DQ" if ct.outcome == "DQ" else with_unit(ct.raw_value, t.unit) or ct.outcome)
                               if ct else None)
                for t in other_tasks:
                    vs = sorted(current.get((eid, t.id), []), key=lambda a: a[0])
                    row.append(", ".join(filter(None, (_fmt_version(v, t.unit) for _, v in vs))) or None)
            row.append(dec_out(cr.raw_total))
            if show_time:
                row.append(dec_out(cr.time_penalty_seconds))
            if show_pts:
                row.append(dec_out(cr.points_deduction))
            if show_pct:
                row.append(dec_out(cr.percent_reduction))
            row += [dec_out(cr.final_value), cr.outcome, rk.provisional if rk else None]
            rows.append(row)
        sections.append(Section(f"{c.name} ({len(rows)})", cols, rows))
    return sections


def rpt_round_results(db, p, round_id=None, category_id=None, **_) -> Report:
    r = ensure_fresh(db, p, _round(db, round_id))
    return Report("Round results", round_header(db, r), _results_sections(db, r, category_id, True),
                  f"round-{r.code}-results")


def rpt_merit(db, p, round_id=None, category_id=None, **_) -> Report:
    r = ensure_fresh(db, p, _round(db, round_id))
    return Report("Merit list", round_header(db, r), _results_sections(db, r, category_id, False), f"round-{r.code}-merit",
                  landscape=False)


def rpt_qualified(db, p, round_id=None, category_id=None, **_) -> Report:
    r = ensure_fresh(db, p, _round(db, round_id))
    people = _people(db, r.edition_id)
    calc = {c.enrollment_id: c for c in db.scalars(select(CalcResult).where(CalcResult.round_id == r.id))}
    ranks = {k.enrollment_id: k for k in db.scalars(select(Ranking).where(Ranking.round_id == r.id))}
    decisions = {d.enrollment_id: d for d in db.scalars(select(QualificationDecision).where(
        QualificationDecision.round_id == r.id, QualificationDecision.superseded_by.is_(None),
        QualificationDecision.decision == "QUALIFIED"))}
    final = bool(decisions)
    header = round_header(db, r) + ([] if final else ["PROVISIONAL: round not locked; showing provisional IN rows"])
    unit = next(iter(calc.values())).result_unit if calc else "SECONDS"
    cols = ["Rank", "Reg No", "Name", "College", f"Final ({u(unit)})", "Basis"]
    sections = []
    for c in _categories(db, r.edition_id, category_id):
        if final:
            ids = [e for e in decisions if people.get(e, {}).get("category_id") == c.id]
        else:
            ids = [e for e, k in ranks.items() if k.category_id == c.id and k.provisional == "IN"]
        ids.sort(key=lambda e: ranks[e].rank_no if e in ranks else 10 ** 9)
        rows = [[ranks[e].rank_no if e in ranks else "-", people[e]["reg"], people[e]["name"], people[e]["college"],
                 dec_out(calc[e].final_value) if e in calc else None,
                 decisions[e].basis if e in decisions else "PROVISIONAL"] for e in ids if e in people]
        sections.append(Section(f"{c.name} - qualified ({len(rows)})", cols, rows, [7, 11, 26, 28, 12, 16]))
    return Report("Qualified participants", header, sections, f"round-{r.code}-qualified", landscape=False)


def rpt_penalties(db, p, round_id=None, category_id=None, **_) -> Report:
    r = _round(db, round_id)
    people = _people(db, r.edition_id)
    tasks = {t.id: t for t in db.scalars(select(Task).where(Task.round_id == r.id))}
    types = {t.id: t for t in db.scalars(select(PenaltyType).where(PenaltyType.edition_id == r.edition_id))}
    users = {x.id: x.full_name for x in db.scalars(select(User))}
    revs = defaultdict(list)
    q = (select(PenaltyEventRevision).join(PenaltyEvent, PenaltyEvent.id == PenaltyEventRevision.penalty_event_id)
         .where(PenaltyEvent.round_id == r.id).order_by(PenaltyEventRevision.penalty_event_id,
                                                        PenaltyEventRevision.revision_no))
    for rv in db.scalars(q):
        revs[rv.penalty_event_id].append(rv)
    cols = ["Reg No", "Name", "Task", "Penalty", "Effect", "Count", "Value override", "Status", "Proposed",
            "Decided", "Remark text", "History"]
    sections = []
    for c in _categories(db, r.edition_id, category_id):
        rows = []
        for ev in db.scalars(select(PenaltyEvent).where(PenaltyEvent.round_id == r.id).order_by(PenaltyEvent.id)):
            x = people.get(ev.enrollment_id)
            if not x or x["category_id"] != c.id:
                continue
            chain = revs.get(ev.id, [])
            cur = chain[-1] if chain else None
            pt = types.get(cur.penalty_type_id) if cur else None
            first = chain[0] if chain else None
            decided = next((rv for rv in reversed(chain) if rv.action in ("CONFIRM", "REJECT", "OVERRIDE")), None)
            hist = "\n".join(f"r{rv.revision_no} {rv.action} -> {rv.status_after} by {users.get(rv.actor_id, rv.actor_id)} "
                             f"{rv.created_at:%Y-%m-%d %H:%M}" + (f" ({rv.reason})" if rv.reason else "") for rv in chain)
            rows.append([x["reg"], x["name"], tasks[ev.task_id].name if ev.task_id in tasks else "Round total",
                         pt.label if pt else None, f"{pt.effect} ({u(pt.value_unit)})" if pt else None,
                         cur.count if cur else None,
                         with_unit(cur.value_override, pt.value_unit if pt else None) if cur else None,
                         ev.current_status,
                         f"{users.get(first.actor_id, '')} {first.created_at:%Y-%m-%d %H:%M}" if first else None,
                         f"{users.get(decided.actor_id, '')} {decided.created_at:%Y-%m-%d %H:%M}" if decided else None,
                         first.source_text if first else None, hist])
        sections.append(Section(f"{c.name} ({len(rows)})", cols, rows, [10, 20, 14, 16, 18, 6, 10, 11, 18, 18, 18, 40]))
    return Report("Penalty report", round_header(db, r), sections, f"round-{r.code}-penalties")


def rpt_participant_history(db, p, enrollment_id=None, **_) -> Report:
    if not enrollment_id:
        raise AppError("VALIDATION_FAILED", "enrollment_id is required")
    e = db.get(Enrollment, enrollment_id)
    if e is None:
        raise not_found("Participant")
    pt = db.get(Participant, e.participant_id)
    col = db.get(College, e.college_id)
    cat = db.get(Category, e.category_id)
    users = {x.id: x.full_name for x in db.scalars(select(User))}
    sections = []
    for r in db.scalars(select(Round).where(Round.edition_id == e.edition_id).order_by(Round.seq)):
        rp = db.scalar(select(RoundParticipant).where(RoundParticipant.round_id == r.id,
                                                      RoundParticipant.enrollment_id == e.id))
        cr = db.scalar(select(CalcResult).where(CalcResult.round_id == r.id, CalcResult.enrollment_id == e.id))
        rk = db.scalar(select(Ranking).where(Ranking.round_id == r.id, Ranking.enrollment_id == e.id))
        has_cells = db.scalar(select(func.count()).select_from(ResultCell).where(ResultCell.round_id == r.id,
                                                                                 ResultCell.enrollment_id == e.id))
        if not rp and not has_cells:
            continue
        tasks = {t.id: t for t in db.scalars(select(Task).where(Task.round_id == r.id))}
        rows = []
        q = (select(ResultCell, TaskResultVersion).join(TaskResultVersion, TaskResultVersion.cell_id == ResultCell.id)
             .where(ResultCell.round_id == r.id, ResultCell.enrollment_id == e.id)
             .order_by(ResultCell.task_id, ResultCell.attempt_no, TaskResultVersion.version_no))
        for cell, v in db.execute(q):
            t = tasks.get(cell.task_id)
            rows.append([t.name if t else cell.task_id, cell.attempt_no, v.version_no,
                         _fmt_version(v, t.unit if t else ""), v.change_kind, v.source, v.reason,
                         users.get(v.actor_id), f"{v.created_at:%Y-%m-%d %H:%M}",
                         "current" if cell.current_version_id == v.id else ""])
        summary = (f"Status in round: {rp.status if rp else '-'}  |  Final: "
                   f"{with_unit(cr.final_value, cr.result_unit) if cr and cr.final_value is not None else '-'}  |  "
                   f"Outcome: {cr.outcome if cr else '-'}  |  Rank: {rk.rank_no if rk else '-'}")
        sections.append(Section(f"{r.name} - {summary}", ["Task", "Attempt", "Version", "Value", "Change", "Source",
                                                          "Reason", "By", "At", ""], rows,
                                [20, 7, 7, 12, 12, 8, 24, 16, 15, 7]))
        prow = []
        q = (select(PenaltyEvent, PenaltyEventRevision)
             .join(PenaltyEventRevision, PenaltyEventRevision.penalty_event_id == PenaltyEvent.id)
             .where(PenaltyEvent.round_id == r.id, PenaltyEvent.enrollment_id == e.id)
             .order_by(PenaltyEvent.id, PenaltyEventRevision.revision_no))
        types = {t.id: t for t in db.scalars(select(PenaltyType).where(PenaltyType.edition_id == e.edition_id))}
        for ev, rv in db.execute(q):
            pt_ = types.get(rv.penalty_type_id)
            prow.append([ev.id, tasks[ev.task_id].name if ev.task_id in tasks else "Round total",
                         pt_.label if pt_ else rv.penalty_type_id, rv.revision_no, rv.action, rv.status_after, rv.count,
                         rv.reason or rv.source_text, users.get(rv.actor_id), f"{rv.created_at:%Y-%m-%d %H:%M}"])
        if prow:
            sections.append(Section(f"{r.name} - penalties", ["Event", "Task", "Penalty", "Rev", "Action", "Status",
                                                              "Count", "Reason / text", "By", "At"], prow))
        rrow = []
        q = (select(Remark, RemarkRevision).join(RemarkRevision, RemarkRevision.remark_id == Remark.id)
             .where(Remark.round_id == r.id, Remark.enrollment_id == e.id).order_by(Remark.id, RemarkRevision.revision_no))
        for rm, rv in db.execute(q):
            rrow.append([rm.id, rv.revision_no, rv.action, rv.kind, rv.body, rv.status_after, users.get(rv.actor_id),
                         f"{rv.created_at:%Y-%m-%d %H:%M}"])
        if rrow:
            sections.append(Section(f"{r.name} - remarks", ["Remark", "Rev", "Action", "Kind", "Text", "Status", "By",
                                                            "At"], rrow))
    return Report("Participant history",
                  [f"{pt.full_name} ({e.registration_no}) - {col.name} - {cat.name}", f"Status: {e.status}",
                   f"Generated {utcnow():%Y-%m-%d %H:%M} UTC"], sections, f"participant-{e.registration_no}")


def rpt_college_summary(db, p, edition_id, round_id=None, **_) -> Report:
    ed = db.get(Edition, edition_id)
    if ed is None:
        raise not_found("Edition")
    cats = _categories(db, edition_id, None)
    people = _people(db, edition_id)
    r = _round(db, round_id) if round_id else None
    qualified, ranked = set(), set()
    if r:
        qualified = set(db.scalars(select(QualificationDecision.enrollment_id).where(
            QualificationDecision.round_id == r.id, QualificationDecision.superseded_by.is_(None),
            QualificationDecision.decision == "QUALIFIED")))
        ranked = set(db.scalars(select(CalcResult.enrollment_id).where(CalcResult.round_id == r.id,
                                                                       CalcResult.outcome == "RANKED")))
    by_college: dict[str, dict] = {}
    for eid, x in people.items():
        d = by_college.setdefault(x["college"], {"university": x["university"], "cats": defaultdict(int), "total": 0,
                                                 "ranked": 0, "qualified": 0})
        d["cats"][x["category_id"]] += 1
        d["total"] += 1
        d["ranked"] += eid in ranked
        d["qualified"] += eid in qualified
    cols = ["College", "University"] + [c.name for c in cats] + ["Total"] + (["Ranked", "Qualified"] if r else [])
    rows = []
    for name, d in sorted(by_college.items()):
        rows.append([name, d["university"]] + [d["cats"].get(c.id, 0) for c in cats] + [d["total"]]
                    + ([d["ranked"], d["qualified"]] if r else []))
    sub = [ed.name] + (round_header(db, r)[1:2] if r else []) + [f"Generated {utcnow():%Y-%m-%d %H:%M} UTC"]
    return Report("College summary", sub, [Section("", cols, rows, [30, 26] + [12] * (len(cols) - 2))], "college-summary")


def rpt_task_stats(db, p, round_id=None, category_id=None, **_) -> Report:
    r = _round(db, round_id)
    people = _people(db, r.edition_id)
    tasks = list(db.scalars(select(Task).where(Task.round_id == r.id).order_by(Task.sort_order, Task.id)))
    current = _current_values(db, r.id)
    sections = []
    for c in _categories(db, r.edition_id, category_id):
        rows = []
        for t in tasks:
            vals, grades = [], defaultdict(int)
            for (eid, tid), lst in current.items():
                if tid != t.id or people.get(eid, {}).get("category_id") != c.id:
                    continue
                ok = [v for _, v in lst if v.status == "OK"]
                if not ok:
                    continue
                if t.measure == "GRADE":
                    for v in ok[-1:]:
                        grades[v.value_grade] += 1
                    continue
                nums = [v.value_num for v in ok if v.value_num is not None]
                if nums:
                    vals.append(min(nums) if t.better == "LOWER" else max(nums))
            if t.measure == "GRADE":
                rows.append([t.name, u(t.unit), sum(grades.values()), "-", "-", "-", "-", "-",
                             ", ".join(f"{g}: {n}" for g, n in sorted(grades.items()))])
                continue
            if vals:
                mean = (sum(vals, Decimal(0)) / len(vals)).quantize(Decimal("0.001"))
                med = Decimal(str(statistics.median(vals))).quantize(Decimal("0.001"))
                best = min(vals) if t.better == "LOWER" else max(vals)
                worst = max(vals) if t.better == "LOWER" else min(vals)
                rows.append([t.name, u(t.unit), len(vals), dec_out(mean), dec_out(med), dec_out(best), dec_out(worst),
                             dec_out(max(vals) - min(vals)), f"{t.better.lower()} is better"])
            else:
                rows.append([t.name, u(t.unit), 0, "-", "-", "-", "-", "-", ""])
        sections.append(Section(c.name, ["Task", "Unit", "Valid results", "Mean", "Median", "Best", "Worst", "Spread",
                                         "Notes"], rows, [22, 7, 10, 10, 10, 10, 10, 10, 26]))
    return Report("Task statistics", round_header(db, r), sections, f"round-{r.code}-task-stats")


def rpt_import_errors(db, p, batch_id=None, **_) -> Report:
    if not batch_id:
        raise AppError("VALIDATION_FAILED", "batch_id is required")
    b = db.get(ImportBatch, batch_id)
    if b is None:
        raise not_found("Import batch")
    from app.domains.imports.service import check_batch_access

    check_batch_access(p, b)
    rows = []
    for r in db.scalars(select(ImportRow).where(ImportRow.batch_id == b.id,
                                                ImportRow.status.in_(("ERROR", "WARNING", "SKIPPED")))
                        .order_by(ImportRow.row_no)):
        pl = r.payload or {}
        rows.append([r.row_no, r.status, pl.get("full_name") or pl.get("name"), pl.get("reg_no"),
                     "\n".join(m.get("message", "") for m in (r.messages or []))])
    c = b.counts or {}
    return Report(f"Import #{b.id} report", [f"{b.kind} - status {b.status}",
                                             f"Rows {c.get('total', 0)}, OK {c.get('ok', 0)}, warnings "
                                             f"{c.get('warning', 0)}, errors {c.get('error', 0)}"],
                  [Section("", ["Row", "Status", "Name", "Reg No", "Messages"], rows, [6, 9, 22, 11, 60])],
                  f"import-{b.id}-errors", landscape=False)


BUILDERS = {
    "participants": rpt_participants, "round-results": rpt_round_results, "penalties": rpt_penalties,
    "qualified": rpt_qualified, "merit": rpt_merit, "participant-history": rpt_participant_history,
    "college-summary": rpt_college_summary, "task-stats": rpt_task_stats, "import-errors": rpt_import_errors,
}


def edition_of(db: Session, *, edition_id=None, round_id=None, enrollment_id=None, batch_id=None) -> int | None:
    if edition_id:
        return edition_id
    if round_id and (r := db.get(Round, round_id)):
        return r.edition_id
    if enrollment_id and (e := db.get(Enrollment, enrollment_id)):
        return e.edition_id
    if batch_id and (b := db.get(ImportBatch, batch_id)):
        return b.edition_id
    return None

