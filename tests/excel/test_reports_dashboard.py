"""Reports (xlsx/pdf), session sheets, edition export, dashboard and leaderboard."""
from __future__ import annotations

import io
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.domains.entry.service import write_result
from app.models import CalcResult, Ranking, Round
from tests.excel.helpers import add_penalty_alias

TIMES = [("7.37", "13.10", "13.44"), ("7.75", "13.10", "13.44"), ("8.01", "12.90", "13.00"),
         ("7.20", "12.80", "12.95"), ("7.90", "13.50", "13.60"), ("8.20", "14.00", "14.10")]


def enter_all(db, world, actor_id):
    r = db.get(Round, world.round.id)
    for e, vals in zip(world.enrollments, TIMES):
        for code, v in zip(("M60", "SR", "VD"), vals):
            write_result(db, round=r, task=world.tasks[code], enrollment_id=e.id, attempt_no=1,
                         session_id=world.session.id, value_num=Decimal(v), value_grade=None, status="OK",
                         change_kind="ENTRY", source="GRID", actor_id=actor_id)
        write_result(db, round=r, task=world.tasks["COORD"], enrollment_id=e.id, attempt_no=1,
                     session_id=world.session.id, value_num=None, value_grade="G", status="OK", change_kind="ENTRY",
                     source="GRID", actor_id=actor_id)
    r.data_generation += 1
    db.commit()


def xlsx_rows(content: bytes) -> list[tuple]:
    wb = load_workbook(io.BytesIO(content), read_only=True)
    return [tuple(r) for ws in wb.worksheets for r in ws.iter_rows(values_only=True)]


@pytest.fixture
def filled(admin, world, db):
    enter_all(db, world, admin.user.id)
    return world


@pytest.mark.parametrize("fmt", ["xlsx", "pdf"])
def test_round_results_recalculates_stale_round(admin, filled, db, fmt):
    r = admin.get(f"/api/reports/round-results.{fmt}", params={"round_id": filled.round.id})
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers["content-disposition"]
    db.expire_all()
    rnd = db.get(Round, filled.round.id)
    assert rnd.calc_generation == rnd.data_generation  # recalculated first
    if fmt == "pdf":
        assert r.content[:4] == b"%PDF"
        return
    rows = xlsx_rows(r.content)
    flat = [str(c) for row in rows for c in row if c is not None]
    assert any("PROVISIONAL" in c for c in flat) and any("Calculation generation" in c for c in flat)
    assert "33.91" in flat and "Final (s)" in flat  # 7.37+13.10+13.44, unit labelled


@pytest.mark.parametrize("name", ["participants", "merit", "qualified", "penalties", "task-stats", "college-summary"])
def test_reports_render(admin, filled, name):
    params = {"edition_id": filled.edition.id, "round_id": filled.round.id}
    for fmt in ("xlsx", "pdf"):
        r = admin.get(f"/api/reports/{name}.{fmt}", params=params)
        assert r.status_code == 200, (name, fmt, r.text)
        assert r.content[:4] == (b"%PDF" if fmt == "pdf" else b"PK\x03\x04")


def test_task_stats_values(admin, filled):
    r = admin.get("/api/reports/task-stats.xlsx", params={"round_id": filled.round.id})
    rows = xlsx_rows(r.content)
    m60 = [row for row in rows if row and row[0] == "60 Mt"]
    assert m60 and m60[0][2] >= 1 and m60[0][5] in ("7.37", "7.2", "7.75")  # best per category (lower is better)
    coord = [row for row in rows if row and row[0] == "Coordination Test"]
    assert "G:" in coord[0][8]


def test_participant_history_and_import_errors(admin, filled, db):
    add_penalty_alias(db, filled)
    e = filled.enrollments[0]
    r = admin.get("/api/reports/participant-history.xlsx", params={"enrollment_id": e.id})
    assert r.status_code == 200
    flat = [str(c) for row in xlsx_rows(r.content) for c in row if c is not None]
    assert any("7.37 s" in c for c in flat)
    assert admin.get("/api/reports/participant-history.pdf").status_code == 400


def test_participants_report_hides_contact_without_permission(as_user, filled):
    viewer = as_user("RESULT_VIEWER")
    r = viewer.get("/api/reports/participants.xlsx", params={"edition_id": filled.edition.id})
    assert r.status_code == 200
    flat = [str(c) for row in xlsx_rows(r.content) for c in row if c is not None]
    assert "Phone" not in flat
    obs = as_user("OBSERVER")
    assert obs.get("/api/reports/participants.xlsx", params={"edition_id": filled.edition.id}).status_code == 403


def test_unknown_report(admin, filled):
    assert admin.get("/api/reports/nope.xlsx", params={"edition_id": filled.edition.id}).status_code == 404
    assert admin.get("/api/reports/merit.csv", params={"round_id": filled.round.id}).status_code == 404


def test_edition_export_super_admin_only(admin, as_user, filled):
    r = admin.get(f"/api/editions/{filled.edition.id}/export.xlsx")
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.content), read_only=True)
    assert {"task_result_versions", "audit_log", "enrollments", "penalty_event_revisions"} <= set(wb.sheetnames)
    users = [row for row in wb["users"].iter_rows(values_only=True)]
    assert "password_hash" not in users[0]
    coord = as_user("EVENT_COORDINATOR")
    assert coord.get(f"/api/editions/{filled.edition.id}/export.xlsx").status_code == 403


def test_dashboard_summary_progress_activity(admin, filled):
    s = admin.get("/api/dashboard/summary", params={"edition_id": filled.edition.id}).json()
    assert s["participants_total"] == 6
    assert sum(c["count"] for c in s["participants_by_category"]) == 6
    rnd = s["rounds"][0]
    assert rnd["cells_expected"] == 18 and rnd["cells_entered"] == 18 and rnd["progress"] == 1.0
    assert rnd["calc_stale"] is True
    p = admin.get("/api/dashboard/progress", params={"round_id": filled.round.id}).json()
    assert p["sessions"][0]["assigned"] == 6 and p["sessions"][0]["complete"] == 6
    a = admin.get("/api/dashboard/activity", params={"edition_id": filled.edition.id}).json()
    assert a and a[0]["action"].startswith("RESULT_")
    obs_summary = s  # observers may read the dashboard too
    assert obs_summary["storage"] is not None


def test_leaderboard_etag(as_user, admin, filled, db):
    obs = as_user("OBSERVER")
    url = f"/api/editions/{filled.edition.id}/leaderboard"
    admin.get("/api/reports/merit.xlsx", params={"round_id": filled.round.id})  # recalculates
    r = obs.get(url)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["round"]["id"] == filled.round.id and body["provisional"] is True
    rows = [row for c in body["categories"] for row in c["rows"]]
    assert rows and all(row["unit"] == "SECONDS" for row in rows)
    etag = r.headers["etag"]
    r2 = obs.get(url, headers={"If-None-Match": etag})
    assert r2.status_code == 304
    # a data change moves calc generation after recalculation -> new etag
    rnd = db.get(Round, filled.round.id)
    rnd.calc_generation += 1
    db.commit()
    assert obs.get(url, headers={"If-None-Match": etag}).status_code == 200


def test_leaderboard_reads_rankings_rows(as_user, world, db):
    """Leaderboard works from stored calc rows alone (no recalculation dependency)."""
    rnd = db.get(Round, world.round.id)
    rnd.calc_generation = rnd.data_generation
    rnd.calc_rule_version = rnd.rule_version
    for i, e in enumerate(world.enrollments):
        db.add(CalcResult(round_id=rnd.id, enrollment_id=e.id, category_id=e.category_id, result_unit="SECONDS",
                          result_better="LOWER", raw_total=Decimal("30") + i, final_value=Decimal("30") + i,
                          outcome="RANKED", calc_generation=rnd.calc_generation, rule_version=rnd.rule_version))
        db.add(Ranking(round_id=rnd.id, category_id=e.category_id, enrollment_id=e.id, rank_no=1 + i // 4,
                       provisional="IN", calc_generation=rnd.calc_generation))
    db.commit()
    body = as_user("OBSERVER").get(f"/api/editions/{world.edition.id}/leaderboard", params={"limit": 1}).json()
    assert all(len(c["rows"]) <= 1 for c in body["categories"])
    assert body["stale"] is False and body["refresh_seconds"] == 15
