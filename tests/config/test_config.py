"""Round configuration: rounds, tasks, grades, category rules, lifecycle, penalty types/aliases, sessions."""
from __future__ import annotations

from datetime import date

import pytest

from app.models import (
    PenaltyEvent, PenaltyEventRevision, ResultCell, Round, RoundParticipant, TaskResultVersion,
)


def add_result(db, world, code="M60", enr=0, grade=None):
    t = world.tasks[code]
    e = world.enrollments[enr]
    c = ResultCell(round_id=world.round.id, task_id=t.id, enrollment_id=e.id, attempt_no=1, session_id=world.session.id)
    db.add(c)
    db.flush()
    v = TaskResultVersion(cell_id=c.id, version_no=1, value_num=None if grade else 7.37, value_grade=grade, unit=t.unit,
                          status="OK", change_kind="ENTRY", source="GRID", actor_id=1)
    db.add(v)
    db.flush()
    c.current_version_id, c.current_version_no, c.current_status = v.id, 1, "OK"
    db.commit()
    return c


def admin_id(db):
    from app.models import User
    return db.query(User).first().id


# ------------------------------------------------------------------------- rounds
def test_round_crud_and_duplicates(admin, world):
    ed = world.edition.id
    r = admin.post(f"/api/editions/{ed}/rounds", json={"seq": 2, "code": "r1", "name": "Round 1", "kind": "ELIMINATION"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["code"] == "R1" and body["status"] == "DRAFT" and len(body["category_configs"]) == 4
    assert admin.post(f"/api/editions/{ed}/rounds", json={"seq": 2, "code": "X", "name": "Dup", "kind": "FINAL"}).status_code == 409
    assert admin.post(f"/api/editions/{ed}/rounds", json={"seq": 3, "code": "R1", "name": "Dup", "kind": "FINAL"}).status_code == 409
    assert admin.post(f"/api/editions/{ed}/rounds", json={"seq": 3, "code": "R3", "name": "Bad", "kind": "TEAM"}).status_code == 400
    lst = admin.get(f"/api/editions/{ed}/rounds").json()
    assert [x["seq"] for x in lst] == [1, 2]
    rid = body["id"]
    r = admin.patch(f"/api/rounds/{rid}", json={"name": "Round One", "row_version": body["row_version"]})
    assert r.status_code == 200 and r.json()["name"] == "Round One"
    r = admin.patch(f"/api/rounds/{rid}", json={"name": "Stale", "row_version": 1})
    assert r.status_code == 409 and r.json()["code"] == "VERSION_CONFLICT"
    got = admin.get(f"/api/rounds/{world.round.id}").json()
    assert len(got["tasks"]) == 7 and isinstance(got["readiness"], list)
    coord = [t for t in got["tasks"] if t["code"] == "COORD"][0]
    assert [g["grade"] for g in coord["grades"]] == ["E", "G", "S"]


def test_lifecycle_transitions(admin, world, db):
    rid = world.round.id  # OPEN in the factory
    r = admin.post(f"/api/rounds/{rid}/open")
    assert r.status_code == 409 and r.json()["code"] == "INVALID_STATE"
    assert admin.post(f"/api/rounds/{rid}/close-entry").json()["status"] == "ENTRY_CLOSED"
    assert admin.post(f"/api/rounds/{rid}/reopen-entry").json()["status"] == "OPEN"
    admin.post(f"/api/rounds/{rid}/close-entry")
    # a PROPOSED penalty blocks submit-review
    from app.models import PenaltyType
    pt = PenaltyType(edition_id=world.edition.id, code="MT", label="Miss touch", effect="ADD_TIME", value_unit="SECONDS")
    db.add(pt)
    db.flush()
    ev = PenaltyEvent(round_id=rid, enrollment_id=world.enrollments[0].id, task_id=world.tasks["SR"].id,
                      current_status="PROPOSED", current_revision_no=1)
    db.add(ev)
    db.commit()
    r = admin.post(f"/api/rounds/{rid}/submit-review")
    assert r.status_code == 409 and r.json()["details"]["proposed"] == 1
    ev = db.get(PenaltyEvent, ev.id)
    ev.current_status = "CONFIRMED"
    db.commit()
    assert admin.post(f"/api/rounds/{rid}/submit-review").json()["status"] == "UNDER_REVIEW"


def test_open_requires_readiness(admin, world):
    ed = world.edition.id
    rid = admin.post(f"/api/editions/{ed}/rounds", json={"seq": 2, "code": "R1", "name": "R1", "kind": "ELIMINATION"}).json()["id"]
    r = admin.post(f"/api/rounds/{rid}/open")
    # a round with no tasks / profile can never be ready
    assert r.status_code == 409 and r.json()["code"] == "CONFIG_INCOMPLETE"
    assert isinstance(r.json()["details"], list) and r.json()["details"]


def test_locked_round_rejects_config(admin, world, db):
    rnd = db.get(Round, world.round.id)
    rnd.status = "LOCKED"
    db.commit()
    rid = world.round.id
    assert admin.post(f"/api/rounds/{rid}/tasks", json={"code": "X", "name": "X", "measure": "TIME", "unit": "SECONDS",
                                                       "better": "LOWER"}).json()["code"] == "ROUND_LOCKED"
    assert admin.patch(f"/api/tasks/{world.tasks['M60'].id}", json={"name": "Sixty"}).json()["code"] == "ROUND_LOCKED"
    assert admin.post(f"/api/rounds/{rid}/close-entry").json()["code"] == "ROUND_LOCKED"
    assert admin.post(f"/api/rounds/{rid}/sessions", json={"venue_id": world.venue.id, "session_date": "2026-12-02",
                                                          "slot_label": "S2"}).json()["code"] == "ROUND_LOCKED"


def test_seed_participants(admin, world, db):
    rid = world.round.id
    db.query(RoundParticipant).filter_by(round_id=rid).delete()
    db.commit()
    assert admin.post(f"/api/rounds/{rid}/seed-participants").json()["added"] == 6
    assert admin.post(f"/api/rounds/{rid}/seed-participants").json()["added"] == 0
    r2 = admin.post(f"/api/editions/{world.edition.id}/rounds", json={"seq": 2, "code": "R1", "name": "R1", "kind": "ELIMINATION"}).json()
    assert admin.post(f"/api/rounds/{r2['id']}/seed-participants").status_code == 422


# ------------------------------------------------------------------------- tasks
def test_task_crud_and_measure_unit(admin, world, db):
    rid = world.round.id
    before = db.get(Round, rid).rule_version
    bad = {"code": "BAD", "name": "Bad", "measure": "TIME", "unit": "REPS", "better": "LOWER"}
    r = admin.post(f"/api/rounds/{rid}/tasks", json=bad)
    assert r.status_code == 400 and "SECONDS" in r.json()["message"]
    ok = {"code": "run", "name": "Run 400", "measure": "TIME", "unit": "SECONDS", "better": "LOWER",
          "min_valid": "30", "max_valid": "300", "max_attempts": 2}
    r = admin.post(f"/api/rounds/{rid}/tasks", json=ok)
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["code"] == "RUN" and t["min_valid"] == "30" and t["max_attempts"] == 2
    db.expire_all()
    assert db.get(Round, rid).rule_version == before + 1
    r = admin.post(f"/api/rounds/{rid}/tasks", json=ok)
    assert r.status_code == 409
    r = admin.patch(f"/api/tasks/{t['id']}", json={"min_valid": "400"})
    assert r.status_code == 400
    r = admin.patch(f"/api/tasks/{t['id']}", json={"measure": "COUNT", "unit": "REPS", "better": "HIGHER"})
    assert r.status_code == 200 and r.json()["measure"] == "COUNT"
    assert admin.delete(f"/api/tasks/{t['id']}").status_code == 200
    # ranking task referenced by scoring profile cannot be deleted
    r = admin.delete(f"/api/tasks/{world.tasks['M60'].id}")
    assert r.status_code == 409 and r.json()["code"] == "IN_USE"


def test_task_frozen_after_results_and_reason_required(admin, world, db):
    add_result(db, world, "M60")
    tid = world.tasks["M60"].id
    r = admin.patch(f"/api/tasks/{tid}", json={"better": "HIGHER", "reason": "x"})
    assert r.status_code == 422 and r.json()["code"] == "BUSINESS_RULE"
    r = admin.patch(f"/api/tasks/{tid}", json={"name": "60 Metres"})
    assert r.status_code == 400 and "reason" in r.json()["message"].lower()
    r = admin.patch(f"/api/tasks/{tid}", json={"name": "60 Metres", "reason": "typo"})
    assert r.status_code == 200
    r = admin.delete(f"/api/tasks/{tid}", params={"reason": "x"})
    assert r.status_code == 409


def test_grades_and_category_rules(admin, world, db):
    coord = world.tasks["COORD"].id
    r = admin.put(f"/api/tasks/{coord}/grades", json={"grades": [{"grade": "e", "ordinal": 1}, {"grade": "g", "ordinal": 2},
                                                                {"grade": "s", "ordinal": 3}, {"grade": "x", "ordinal": 4}]})
    assert r.status_code == 200 and [g["grade"] for g in r.json()["grades"]] == ["E", "G", "S", "X"]
    assert all(g["points"] is None for g in r.json()["grades"])
    assert admin.put(f"/api/tasks/{coord}/grades", json={"grades": [{"grade": "A", "ordinal": 1},
                                                                    {"grade": "A", "ordinal": 2}]}).status_code == 400
    assert admin.put(f"/api/tasks/{world.tasks['M60'].id}/grades", json={"grades": []}).status_code == 400
    add_result(db, world, "COORD", grade="S")
    r = admin.put(f"/api/tasks/{coord}/grades", json={"grades": [{"grade": "E", "ordinal": 1}], "reason": "trim"})
    assert r.status_code == 422
    cat = world.categories["FEMALE_KSV"].id
    r = admin.put(f"/api/tasks/{world.tasks['M60'].id}/category-rules",
                  json={"rules": [{"category_id": cat, "min_standard": "7", "max_standard": "12"}], "reason": "women"})
    assert r.status_code == 200 and r.json()["category_rules"][0]["max_standard"] == "12"
    r = admin.put(f"/api/tasks/{world.tasks['M60'].id}/category-rules",
                  json={"rules": [{"category_id": cat, "min_valid": "9", "max_valid": "3"}], "reason": "x"})
    assert r.status_code == 400


# ------------------------------------------------------------------- penalties
def test_penalty_types_and_aliases(admin, world, db):
    ed = world.edition.id
    r = admin.post("/api/penalty-types", json={"edition_id": ed, "code": "miss_touch", "label": "Miss touch",
                                              "effect": "ADD_TIME"})
    assert r.status_code == 201 and r.json()["value_unit"] == "SECONDS" and "value" not in r.json()
    tid = r.json()["id"]
    assert admin.post("/api/penalty-types", json={"edition_id": ed, "code": "MISS_TOUCH", "label": "Dup",
                                                 "effect": "DISQUALIFY"}).status_code == 409
    r = admin.patch(f"/api/penalty-types/{tid}", json={"effect": "PERCENT_REDUCTION"})
    assert r.json()["value_unit"] == "PERCENT"
    admin.patch(f"/api/penalty-types/{tid}", json={"effect": "ADD_TIME"})
    # first use freezes the effect
    ev = PenaltyEvent(round_id=world.round.id, enrollment_id=world.enrollments[0].id, current_status="PROPOSED")
    db.add(ev)
    db.flush()
    db.add(PenaltyEventRevision(penalty_event_id=ev.id, revision_no=1, action="PROPOSE", penalty_type_id=tid, count=1,
                                status_after="PROPOSED", source="ENTRY", actor_id=admin_id(db)))
    db.commit()
    r = admin.patch(f"/api/penalty-types/{tid}", json={"effect": "SUBTRACT_POINTS"})
    assert r.status_code == 422
    assert admin.patch(f"/api/penalty-types/{tid}", json={"label": "Missed touch"}).status_code == 200
    r = admin.post("/api/penalty-aliases", json={"edition_id": ed, "penalty_type_id": tid, "alias": " miss\xa0touch  sr ",
                                                "task_hint_id": world.tasks["SR"].id})
    assert r.status_code == 201 and r.json()["alias_norm"] == "MISS TOUCH SR"
    aid = r.json()["id"]
    assert admin.post("/api/penalty-aliases", json={"edition_id": ed, "penalty_type_id": tid,
                                                   "alias": "MISS TOUCH SR"}).status_code == 409
    assert len(admin.get("/api/penalty-aliases", params={"edition_id": ed}).json()) == 1
    assert admin.delete(f"/api/penalty-aliases/{aid}").status_code == 200
    assert admin.get("/api/penalty-aliases", params={"edition_id": ed}).json() == []


# --------------------------------------------------------------------- sessions
def test_session_create_and_assignment(admin, world, db):
    rid = world.round.id
    body = {"venue_id": world.venue.id, "session_date": "2026-12-02", "slot_label": "Slot 2"}
    r = admin.post(f"/api/rounds/{rid}/sessions", json=body)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert admin.post(f"/api/rounds/{rid}/sessions", json=body).status_code == 409
    # participants already in session 1 cannot be added here
    e0 = world.enrollments[0].id
    r = admin.put(f"/api/sessions/{sid}/entries", json={"entries": [{"enrollment_id": e0}]})
    assert r.status_code == 422 and r.json()["details"]["conflicts"][0]["enrollment_id"] == e0
    # free them from session 1, then assign with auto SR numbers
    s1 = world.session.id
    keep = [{"enrollment_id": e.id} for e in world.enrollments[2:]]
    assert admin.put(f"/api/sessions/{s1}/entries", json={"entries": keep}).status_code == 200
    r = admin.put(f"/api/sessions/{sid}/entries", json={"entries": [{"enrollment_id": world.enrollments[1].id, "sr_no": 1},
                                                                   {"enrollment_id": e0}]})
    assert r.status_code == 200, r.text
    assert [(x["sr_no"], x["enrollment_id"]) for x in r.json()["entries"]] == [(1, world.enrollments[1].id), (2, e0)]
    elig = admin.get(f"/api/rounds/{rid}/eligible").json()
    assert elig["total"] == 0
    assert admin.put(f"/api/sessions/{sid}/entries", json={"entries": [{"enrollment_id": e0}, {"enrollment_id": e0}]}).status_code == 400


def test_cannot_remove_participant_with_results(admin, world, db):
    add_result(db, world, "M60", enr=0)
    keep = [{"enrollment_id": e.id} for e in world.enrollments[1:]]
    r = admin.put(f"/api/sessions/{world.session.id}/entries", json={"entries": keep})
    assert r.status_code == 422 and world.enrollments[0].id in r.json()["details"]["enrollment_ids"]


def test_only_eligible_assignable_and_date_warning(admin, world, db):
    rp = db.query(RoundParticipant).filter_by(round_id=world.round.id, enrollment_id=world.enrollments[0].id).one()
    rp.status = "WITHDRAWN"
    ed = world.edition
    ed.starts_on, ed.ends_on = date(2026, 12, 1), date(2026, 12, 5)
    db.commit()
    r = admin.post(f"/api/rounds/{world.round.id}/sessions",
                   json={"venue_id": world.venue.id, "session_date": "2027-01-10", "slot_label": "Late"})
    assert r.status_code == 201 and r.json()["warnings"][0]["code"] == "OUTSIDE_EDITION_DATES"
    r = admin.put(f"/api/sessions/{r.json()['id']}/entries", json={"entries": [{"enrollment_id": world.enrollments[0].id}]})
    assert r.status_code == 422


def test_session_read_scope_and_permissions(as_user, world):
    other = as_user("SCORE_ENTRY", scopes=[{"edition_id": world.edition.id, "round_id": world.round.id,
                                            "session_id": None}])
    assert other.get(f"/api/sessions/{world.session.id}").status_code == 200
    assert len(other.get(f"/api/rounds/{world.round.id}/sessions").json()) == 1
    assert other.post(f"/api/rounds/{world.round.id}/sessions",
                      json={"venue_id": world.venue.id, "session_date": "2026-12-02", "slot_label": "x"}).status_code == 403
    unscoped = as_user("SCORE_ENTRY")
    r = unscoped.get(f"/api/sessions/{world.session.id}")
    assert r.status_code == 403 and r.json()["code"] == "OUT_OF_SCOPE"
    assert unscoped.get(f"/api/rounds/{world.round.id}/sessions").json() == []
    viewer = as_user("RESULT_VIEWER")
    assert viewer.post("/api/penalty-types", json={"edition_id": world.edition.id, "code": "A", "label": "Abc",
                                                   "effect": "ADD_TIME"}).status_code == 403
    assert viewer.post(f"/api/rounds/{world.round.id}/close-entry").status_code == 403


@pytest.mark.parametrize("measure,unit", [("COUNT", "SECONDS"), ("GRADE", "POINTS"), ("DISTANCE", "REPS")])
def test_measure_unit_matrix(admin, world, measure, unit):
    r = admin.post(f"/api/rounds/{world.round.id}/tasks",
                   json={"code": "Z", "name": "Z", "measure": measure, "unit": unit, "better": "HIGHER"})
    assert r.status_code == 400
