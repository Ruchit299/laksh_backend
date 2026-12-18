"""Excel imports: participant + result preview/mapping/commit/duplicate/revert, outage, malformed files."""
from __future__ import annotations

import time
from decimal import Decimal

from sqlalchemy import func, select

from app.excel.remarks_parser import parse_remarks, task_hint_index, load_aliases
from app.models import (
    Enrollment, ImportBatch, PenaltyEvent, ResultCell, Round, RoundParticipant, TaskResultVersion,
)
from tests.excel.helpers import (
    add_penalty_alias, fill_template, macro_xlsx, names, participant_sheet, result_sheet,
)

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def up_results(client, world, data, name="sheet.xlsx", **form):
    return client.post(f"/api/sessions/{world.session.id}/imports", data=form,
                       files={"file": (name, data, XLSX)})


def sample_rows(db, world):
    n = names(db, world)
    return [
        [1, n[0].replace(" ", "\xa0"), "LDRP Institute", "0:07:37", "13.10", "13.44", "33.91", 30, 25, "2.10", "S",
         "1 MISS TOUCH SR"],
        [2, n[1], "LDRP Institute", "7.75", "13.10", "Foul", "", 28, 20, "1.95", "G", ""],
        [3, n[2], "LDRP Institute", "8.01", "12.90", "13.00", "35.00", 26, 18, "2.00", "E", "INSIDE CONE(VD)"],
    ]


# ------------------------------------------------------------------------------------------- results
def test_result_import_preview_commit_and_values(admin, world, db):
    add_penalty_alias(db, world)
    r = up_results(admin, world, result_sheet(sample_rows(db, world)))
    assert r.status_code == 201, r.text
    b = r.json()
    c = b["counts"]
    assert b["status"] == "VALIDATED" and c["total"] == 3 and c["unmapped_columns"] == []
    assert c["header_row"] == 6
    rows = admin.get(f"/api/imports/{b['id']}/rows").json()["items"]
    r1 = rows[0]["payload"]
    m60 = str(world.tasks["M60"].id)
    assert r1["values"][m60]["value"] == "7.37" and r1["values"][m60]["unit"] == "SECONDS"
    assert r1["total_computed"] == "33.91" and r1["total_mismatch"] is False
    assert r1["parsed_penalties"][0]["count"] == 1 and r1["parsed_penalties"][0]["task_id"] == world.tasks["SR"].id
    assert rows[0]["status"] == "WARNING"  # matched by name
    assert rows[1]["payload"]["values"][str(world.tasks["VD"].id)]["status"] == "FOUL"
    assert rows[1]["payload"]["values"][str(world.tasks["COORD"].id)]["grade"] == "G"
    assert rows[2]["payload"]["total_mismatch"] is True  # 8.01+12.90+13.00 = 33.91 != 35.00
    assert rows[2]["payload"]["unknown_remarks"] == ["INSIDE CONE(VD)"]

    gen0 = db.get(Round, world.round.id).data_generation
    r = admin.post(f"/api/imports/{b['id']}/commit", json={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "COMMITTED"
    db.expire_all()
    assert db.get(Round, world.round.id).data_generation == gen0 + 1
    n_cells = db.scalar(select(func.count()).select_from(ResultCell).where(ResultCell.round_id == world.round.id))
    assert n_cells == 3 * 7  # 7 task columns per row
    assert db.scalar(select(func.count()).select_from(PenaltyEvent)) == 1
    v = db.scalars(select(TaskResultVersion).where(TaskResultVersion.change_kind == "IMPORT")).first()
    assert v.import_batch_id == b["id"] and v.source == "EXCEL"


def test_duplicate_file_needs_confirmation(admin, world, db):
    data = result_sheet(sample_rows(db, world)[:2])
    b1 = up_results(admin, world, data).json()
    assert admin.post(f"/api/imports/{b1['id']}/commit", json={}).status_code == 200
    b2 = up_results(admin, world, data).json()
    codes = [w["code"] for w in b2["counts"]["warnings"]]
    assert "DUPLICATE_FILE_WARNING" in codes and b2["duplicate_of_batch_id"] == b1["id"]
    rows = admin.get(f"/api/imports/{b2['id']}/rows").json()["items"]
    assert all(v["unchanged"] for row in rows for v in row["payload"]["values"].values())
    r = admin.post(f"/api/imports/{b2['id']}/commit", json={})
    assert r.status_code == 409 and r.json()["code"] == "DUPLICATE"
    r = admin.post(f"/api/imports/{b2['id']}/commit", json={"confirm_duplicate": True})
    assert r.status_code == 200


def test_unmapped_column_needs_mapping(admin, world, db):
    rows = [r + ["5"] for r in sample_rows(db, world)[:1]]
    b = up_results(admin, world, result_sheet(rows, extra_headers=["Marks"])).json()
    assert b["counts"]["unmapped_columns"] == ["Marks"]
    r = admin.post(f"/api/imports/{b['id']}/commit", json={})
    assert r.status_code == 422 and r.json()["code"] == "IMPORT_HAS_ERRORS"
    r = admin.post(f"/api/imports/{b['id']}/mapping", json={"mapping": {"Marks": "ignore"}, "save_as": "2023 KSV sheet"})
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["unmapped_columns"] == [] and r.json()["mapping_profile_id"]
    assert admin.post(f"/api/imports/{b['id']}/commit", json={}).status_code == 200
    profiles = admin.get("/api/imports/mapping-profiles", params={"edition_id": world.edition.id}).json()
    assert profiles[0]["name"] == "2023 KSV sheet"


def test_revert_restores_and_skips_later_edits(admin, world, db):
    from app.domains.entry.service import write_result

    add_penalty_alias(db, world)
    b = up_results(admin, world, result_sheet(sample_rows(db, world)[:2])).json()
    assert admin.post(f"/api/imports/{b['id']}/commit", json={}).status_code == 200
    # a later manual correction on one imported cell
    e0 = world.enrollments[0]
    r = db.get(Round, world.round.id)
    write_result(db, round=r, task=world.tasks["M60"], enrollment_id=e0.id, attempt_no=1, session_id=world.session.id,
                 value_num=Decimal("7.40"), value_grade=None, status="OK", change_kind="ENTRY", source="GRID",
                 actor_id=admin.user.id)
    db.commit()
    res = admin.post(f"/api/imports/{b['id']}/revert", json={"reason": "wrong session file"})
    assert res.status_code == 200, res.text
    out = res.json()["result"]
    assert len(out["skipped_cells"]) == 1 and out["penalties_withdrawn"] == 1
    db.expire_all()
    cells = db.scalars(select(ResultCell).where(ResultCell.round_id == world.round.id)).all()
    statuses = {c.id: c.current_status for c in cells}
    skipped_id = out["skipped_cells"][0]["cell_id"]
    assert statuses[skipped_id] == "OK"
    assert all(s == "CLEARED" for cid, s in statuses.items() if cid != skipped_id)
    # confirm the skipped cell in a second pass
    res = admin.post(f"/api/imports/{b['id']}/revert", json={"reason": "also this one", "confirm_cells": [skipped_id]})
    assert res.status_code == 200
    db.expire_all()
    assert db.get(ResultCell, skipped_id).current_status == "CLEARED"
    assert db.get(ImportBatch, b["id"]).status == "REVERTED"


def test_template_round_trip(admin, world, db):
    r = admin.get(f"/api/sessions/{world.session.id}/sheet.xlsx")
    assert r.status_code == 200 and r.headers["content-type"].startswith(XLSX)
    e = world.enrollments
    data = fill_template(r.content, {e[0].id: ["7.5", "13.2", "13.3", 20, 15, "2.2", "S"],
                                     e[1].id: ["8.1", "DNS", "", "", "", "", ""]})
    b = up_results(admin, world, data, name="filled.xlsx")
    assert b.status_code == 201, b.text
    b = b.json()
    assert b["template_version"] == "laksh-sheet-v1" and b["counts"]["unmapped_columns"] == []
    rows = admin.get(f"/api/imports/{b['id']}/rows").json()["items"]
    assert [x["matched_enrollment_id"] for x in rows[:2]] == [e[0].id, e[1].id]
    assert all(x["status"] == "OK" for x in rows[:2])
    assert admin.post(f"/api/imports/{b['id']}/commit", json={}).status_code == 200
    assert admin.get(f"/api/sessions/{world.session.id}/sheet.pdf").content[:4] == b"%PDF"


def test_errors_unknown_participant_and_bad_values(admin, world, db):
    rows = [[1, "Nobody Here", "X", "abc", "13.1", "13.2", "", "", "", "", "Z", ""]]
    b = up_results(admin, world, result_sheet(rows)).json()
    row = admin.get(f"/api/imports/{b['id']}/rows").json()["items"][0]
    codes = {m["code"] for m in row["messages"]}
    assert row["status"] == "ERROR" and "NOT_IN_SESSION" in codes and "INVALID_TIME_FORMAT" in codes
    r = admin.post(f"/api/imports/{b['id']}/commit", json={})
    assert r.status_code == 422
    rep = admin.get(f"/api/imports/{b['id']}/errors.xlsx")
    assert rep.status_code == 200 and rep.content[:2] == b"PK"


def test_venue_and_date_mismatch_warning(admin, world, db):
    from app.models import Venue
    db.add(Venue(name="Kadi", name_norm="KADI"))
    db.commit()
    data = result_sheet(sample_rows(db, world)[:1], venue_line="VENUE: KADI  DATE: 05-01-2023")
    b = up_results(admin, world, data).json()
    codes = {w["code"] for w in b["counts"]["warnings"]}
    assert {"VENUE_MISMATCH", "DATE_MISMATCH"} <= codes


def test_locked_round_rejected(admin, world, db):
    r = db.get(Round, world.round.id)
    r.status = "LOCKED"
    db.commit()
    res = up_results(admin, world, result_sheet(sample_rows(db, world)[:1]))
    assert res.status_code == 409 and res.json()["code"] == "ROUND_LOCKED"


def test_storage_outage_creates_nothing(admin, world, db, storage):
    storage.down = True
    res = up_results(admin, world, result_sheet(sample_rows(db, world)[:1]))
    assert res.status_code == 503 and res.json()["code"] == "DOCUMENT_STORAGE_UNAVAILABLE"
    assert db.scalar(select(func.count()).select_from(ImportBatch)) == 0


def test_malformed_and_macro_files(admin, world):
    r = up_results(admin, world, b"PK\x03\x04not really a zip")
    assert r.status_code == 422
    r = up_results(admin, world, macro_xlsx())
    assert r.status_code == 422 and "Macro" in r.json()["message"]
    r = up_results(admin, world, b"hello", name="x.csv")
    assert r.status_code == 415


def test_scoped_operator_only_own_session(as_user, world, db):
    other_scope = {"edition_id": world.edition.id, "round_id": world.round.id, "session_id": None}
    op = as_user("SCORE_ENTRY", scopes=[{**other_scope, "session_id": world.session.id}])
    assert up_results(op, world, result_sheet(sample_rows(db, world)[:1])).status_code == 201
    viewer = as_user("RESULT_VIEWER")
    assert up_results(viewer, world, result_sheet(sample_rows(db, world)[:1])).status_code == 403
    lst = op.get("/api/imports", params={"edition_id": world.edition.id}).json()
    assert lst["total"] == 1


# ------------------------------------------------------------------------------------- remarks parser
def test_remarks_parser(db, world):
    add_penalty_alias(db, world)
    add_penalty_alias(db, world, code="SIDEWAYS", label="Sideways", alias="SIDWAYS")
    aliases = load_aliases(db, world.edition.id)
    hints = task_hint_index(world.tasks.values())
    parsed, unknown = parse_remarks("2 MISS TOUCH SR, SIDWAYS (VD); blah", aliases, hints)
    assert [(p["label"], p["count"], p["task_id"]) for p in parsed] == [
        ("Miss touch", 2, world.tasks["SR"].id), ("Sideways", 1, world.tasks["VD"].id)]
    assert unknown == ["BLAH"]
    assert all("value" not in p for p in parsed)  # never assigns values


# --------------------------------------------------------------------------------------- participants
def test_participant_import_preview_and_commit(admin, world, db):
    rows = [
        [1, "Riya Trivedi", "Female", "LDRP Institute", "9876543210", "riya@example.org"],
        [2, "Karan\xa0Mehta", "Boy", "city arts college", "", "bad-email"],
        [3, "Ghost Person", "M", "Unknown College", "", ""],
        [4, "Aarav Patel", "M", "LDRP Institute", "", ""],  # already registered (world)
        [5, "X", "Q", "LDRP Institute", "", ""],
    ]
    r = admin.post("/api/imports/participants", data={"edition_id": world.edition.id},
                   files={"file": ("players.xlsx", participant_sheet(rows), XLSX)})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["counts"]["total"] == 5 and b["counts"]["error"] == 2 and b["counts"]["duplicates"] == 1
    items = admin.get(f"/api/imports/{b['id']}/rows").json()["items"]
    assert items[0]["payload"]["category_id"] == world.categories["FEMALE_KSV"].id
    assert items[1]["payload"]["category_id"] == world.categories["MALE_NON_KSV"].id
    assert items[1]["status"] == "WARNING"  # bad email dropped
    assert "UNMATCHED_COLLEGE" in {m["code"] for m in items[2]["messages"]}
    r = admin.post(f"/api/imports/{b['id']}/commit", json={})
    assert r.status_code == 200 and r.json()["status"] == "PARTIAL"
    assert r.json()["counts"]["commit"]["committed"] == 2
    regs = sorted(db.scalars(select(Enrollment.registration_no)).all())
    assert regs[-2:] == ["L6-0007", "L6-0008"]
    new_ids = db.scalars(select(Enrollment.id).where(Enrollment.registration_no.in_(["L6-0007", "L6-0008"]))).all()
    assert db.scalar(select(func.count()).select_from(RoundParticipant).where(
        RoundParticipant.enrollment_id.in_(new_ids))) == 2


def test_participant_duplicate_confirmed(admin, world, db):
    rows = [[1, "Aarav Patel", "M", "LDRP Institute", "", ""]]
    b = admin.post("/api/imports/participants", data={"edition_id": world.edition.id},
                   files={"file": ("p.xlsx", participant_sheet(rows), XLSX)}).json()
    r = admin.post(f"/api/imports/{b['id']}/commit", json={})
    assert r.status_code == 422  # only a duplicate, not confirmed -> nothing to commit
    r = admin.post(f"/api/imports/{b['id']}/commit", json={"confirm_rows": [4]})
    assert r.status_code == 200, r.text


def test_participant_import_permissions(as_user, world):
    coach = as_user("COACH")
    r = coach.post("/api/imports/participants", data={"edition_id": world.edition.id},
                   files={"file": ("p.xlsx", participant_sheet([[1, "A B", "M", "LDRP Institute", "", ""]]), XLSX)})
    assert r.status_code == 403


def test_participant_import_3000_rows_fast(admin, world):
    rows = [[i, f"Player Number {i}", "M" if i % 2 else "F", "LDRP Institute" if i % 3 else "City Arts College",
             "", ""] for i in range(1, 3001)]
    t0 = time.perf_counter()
    b = admin.post("/api/imports/participants", data={"edition_id": world.edition.id},
                   files={"file": ("big.xlsx", participant_sheet(rows), XLSX)})
    assert b.status_code == 201, b.text
    r = admin.post(f"/api/imports/{b.json()['id']}/commit", json={})
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200 and r.json()["counts"]["commit"]["committed"] == 3000
    assert elapsed < 30, elapsed
