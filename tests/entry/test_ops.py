"""Idempotent op batches, conflicts, corrections, scope, revisions (blueprint Rev 2 section 6)."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import (
    PenaltyEventRevision, PenaltyRule, PenaltyType, RemarkRevision, Round, SyncOperation, Task, TaskResultVersion,
)


def u() -> str:
    return str(uuid.uuid4())


def result_op(task_id, enrollment_id, num=None, expected=0, attempt=1, status=None, grade=None, op_id=None, reason=None):
    v = {}
    if num is not None:
        v["num"] = num
    if grade is not None:
        v["grade"] = grade
    if status:
        v["status"] = status
    return {"op_id": op_id or u(), "kind": "RESULT_SET",
            "target": {"task_id": task_id, "enrollment_id": enrollment_id, "attempt_no": attempt},
            "expected_version_no": expected, "value": v, "reason": reason}


def send(c, session_id, ops, batch_id=None):
    return c.post(f"/api/sessions/{session_id}/ops", json={"batch_id": batch_id or u(), "ops": ops})


def count(db, model):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(model))


def test_200_op_batch_retried_is_applied_once(admin, world, db):
    from tests.factories import add_participant

    for i in range(40):
        add_participant(db, world, f"Extra Person {i}", gender="M")
    db.commit()
    tasks = [world.tasks[c] for c in ("M60", "SR", "VD", "SITUP", "PUSHUP")]
    ops = []
    for e in world.enrollments:
        for t in tasks:
            if len(ops) == 200:
                break
            num = "12" if t.measure == "COUNT" else "7.37"
            ops.append(result_op(t.id, e.id, num))
    assert len(ops) == 200
    batch_id = u()
    first = send(admin, world.session.id, ops, batch_id)
    assert first.status_code == 200, first.text
    assert all(r["outcome"] == "APPLIED" and r["replayed"] is False for r in first.json()["results"])
    for _ in range(5):
        again = send(admin, world.session.id, ops, batch_id)
        assert again.status_code == 200
        body = again.json()["results"]
        assert all(r["replayed"] for r in body)
        assert [{k: v for k, v in r.items() if k != "replayed"} for r in body] == \
               [{k: v for k, v in r.items() if k != "replayed"} for r in first.json()["results"]]
    assert count(db, TaskResultVersion) == 200
    assert count(db, SyncOperation) == 200
    db.expire_all()
    assert db.get(Round, world.round.id).data_generation == 1


def test_batch_too_large_and_duplicate_ids(admin, world):
    t, e = world.tasks["M60"], world.enrollments[0]
    r = send(admin, world.session.id, [result_op(t.id, e.id, "7") for _ in range(201)])
    assert r.status_code == 400 and r.json()["code"] == "BATCH_TOO_LARGE"
    oid = u()
    r = send(admin, world.session.id, [result_op(t.id, e.id, "7", op_id=oid), result_op(t.id, e.id, "8", op_id=oid)])
    assert r.status_code == 400


def test_mixed_outcomes_and_chained_edits(admin, world, db):
    t, e = world.tasks["M60"], world.enrollments[0]
    ops = [
        result_op(t.id, e.id, "7.75", expected=0),
        result_op(t.id, e.id, "7.80", expected=1),          # chained: expects the version op1 creates
        result_op(t.id, e.id, "9.99", expected=1),          # stale -> conflict
        result_op(t.id, e.id, "abc", expected=2),           # invalid -> rejected
        result_op(world.tasks["COORD"].id, e.id, grade="S", expected=0),
        result_op(t.id, world.enrollments[1].id, status="FOUL", expected=0),
    ]
    res = send(admin, world.session.id, ops).json()["results"]
    assert [r["outcome"] for r in res] == ["APPLIED", "APPLIED", "CONFLICT", "REJECTED", "APPLIED", "APPLIED"]
    assert res[1]["version_no"] == 2
    assert res[2]["code"] == "VERSION_CONFLICT" and res[2]["current"]["value"] == "7.8"
    assert res[3]["code"] == "INVALID_TIME_FORMAT"
    assert count(db, SyncOperation) == 6  # conflicts and rejections are recorded too
    grid = admin.get(f"/api/sessions/{world.session.id}/grid").json()
    row = next(x for x in grid["rows"] if x["enrollment_id"] == e.id)
    cell = next(c for c in row["cells"] if c["task_id"] == t.id)
    assert cell["value"] == "7.8" and cell["version_no"] == 2
    hist = admin.get(f"/api/result-cells/{cell['cell_id']}/versions").json()["versions"]
    assert [v["value"] for v in hist] == ["7.75", "7.8"]


def test_reused_op_id_with_different_payload(admin, world, db):
    t, e = world.tasks["M60"], world.enrollments[0]
    oid = u()
    send(admin, world.session.id, [result_op(t.id, e.id, "7.1", op_id=oid)])
    r = send(admin, world.session.id, [result_op(t.id, e.id, "7.2", op_id=oid)]).json()["results"][0]
    assert r["outcome"] == "REJECTED" and r["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert count(db, TaskResultVersion) == 1


def test_value_range_and_unit_mismatch(admin, world):
    t, e = world.tasks["M60"], world.enrollments[0]
    bad_unit = result_op(t.id, e.id, "7")
    bad_unit["value"]["unit"] = "POINTS"
    res = send(admin, world.session.id, [result_op(t.id, e.id, "700"), bad_unit,
                                         result_op(t.id, e.id, "7", attempt=2)]).json()["results"]
    assert [r["code"] for r in res] == ["VALUE_OUT_OF_RANGE", "VALIDATION_FAILED", "VALUE_OUT_OF_RANGE"]


def test_locked_round_writes_nothing(admin, world, db):
    db.get(Round, world.round.id).status = "LOCKED"
    db.commit()
    r = send(admin, world.session.id, [result_op(world.tasks["M60"].id, world.enrollments[0].id, "7")])
    assert r.status_code == 409 and r.json()["code"] == "ROUND_LOCKED"
    assert count(db, SyncOperation) == 0


def test_correction_after_close(as_user, world, db):
    op_scope = [{"edition_id": world.edition.id, "round_id": world.round.id, "session_id": world.session.id}]
    operator = as_user("SCORE_ENTRY", scopes=op_scope)
    coord = as_user("EVENT_COORDINATOR")
    t, e = world.tasks["M60"], world.enrollments[0]
    assert send(operator, world.session.id, [result_op(t.id, e.id, "7.5")]).json()["results"][0]["outcome"] == "APPLIED"
    db.get(Round, world.round.id).status = "ENTRY_CLOSED"
    db.commit()
    r = send(operator, world.session.id, [result_op(t.id, e.id, "7.6", expected=1)])
    assert r.status_code == 409 and r.json()["code"] == "ROUND_NOT_OPEN"
    res = send(coord, world.session.id, [result_op(t.id, e.id, "7.6", expected=1),
                                         result_op(t.id, e.id, "7.6", expected=1, reason="stopwatch misread")]).json()
    assert [x["outcome"] for x in res["results"]] == ["REJECTED", "APPLIED"]
    db.expire_all()
    v = db.scalars(select(TaskResultVersion).order_by(TaskResultVersion.id.desc())).first()
    assert v.change_kind == "CORRECTION" and v.reason == "stopwatch misread"


def test_scope_enforced(as_user, world, db):
    from datetime import date

    from app.models import TestSession

    other = TestSession(round_id=world.round.id, venue_id=world.venue.id, session_date=date(2026, 12, 2),
                        slot_label="Slot 2")
    db.add(other)
    db.commit()
    operator = as_user("SCORE_ENTRY", scopes=[{"edition_id": world.edition.id, "round_id": world.round.id,
                                               "session_id": other.id}])
    r = send(operator, world.session.id, [result_op(world.tasks["M60"].id, world.enrollments[0].id, "7")])
    assert r.status_code == 403 and r.json()["code"] == "OUT_OF_SCOPE"
    assert operator.get(f"/api/sessions/{world.session.id}/grid").status_code == 403
    assert operator.get(f"/api/sessions/{other.id}/grid").status_code == 200


def test_participant_not_in_session_rejected(admin, world, db):
    from tests.factories import add_participant

    outsider = add_participant(db, world, "Not Here", session=False)
    db.commit()
    res = send(admin, world.session.id, [result_op(world.tasks["M60"].id, outsider.id, "7")]).json()["results"]
    assert res[0]["outcome"] == "REJECTED" and res[0]["code"] == "BUSINESS_RULE"


def _penalty_setup(db, world, with_rule=True):
    pt = PenaltyType(edition_id=world.edition.id, code="MISS_TOUCH", label="Miss touch", effect="ADD_TIME",
                     value_unit="SECONDS")
    db.add(pt)
    db.flush()
    if with_rule:  # value supplied by the test, never by app code
        db.add(PenaltyRule(round_id=world.round.id, rule_version=world.round.rule_version, penalty_type_id=pt.id,
                           target="TASK", task_id=world.tasks["SR"].id, task_key=world.tasks["SR"].id,
                           value=Decimal("0.5"), max_count=3))
    db.commit()
    return pt


def review(c, round_id, ops):
    return c.post(f"/api/rounds/{round_id}/review/ops", json={"batch_id": u(), "ops": ops})


def test_penalty_lifecycle_revisions(admin, world, db):
    pt = _penalty_setup(db, world)
    e = world.enrollments[0]
    prop = {"op_id": u(), "kind": "PENALTY_PROPOSE", "target": {"enrollment_id": e.id, "task_id": world.tasks["SR"].id},
            "penalty": {"penalty_type_id": pt.id, "count": 1}, "source_text": "1 MISS TOUCH SR"}
    r = send(admin, world.session.id, [prop]).json()["results"][0]
    assert r["outcome"] == "APPLIED" and r["status"] == "PROPOSED"
    ev = r["penalty_event_id"]
    steps = [
        ("PENALTY_CONFIRM", 1, None, {}),
        ("PENALTY_OVERRIDE", 2, "coach saw two touches", {"count": 2}),
        ("PENALTY_REOPEN", 3, "re-check video", {}),
        ("PENALTY_REJECT", 4, "not a touch", {}),
        ("PENALTY_WITHDRAW", 5, "duplicate", {}),
    ]
    for kind, exp, reason, pen in steps:
        out = review(admin, world.round.id, [{"op_id": u(), "kind": kind, "target": {"penalty_event_id": ev},
                                              "expected_revision_no": exp, "reason": reason, "penalty": pen}]).json()
        assert out["results"][0]["outcome"] == "APPLIED", out
    revs = admin.get(f"/api/penalty-events/{ev}/revisions").json()["revisions"]
    assert [x["action"] for x in revs] == ["PROPOSE", "CONFIRM", "OVERRIDE", "REOPEN", "REJECT", "WITHDRAW"]
    assert [x["status_after"] for x in revs] == ["PROPOSED", "CONFIRMED", "CONFIRMED", "PROPOSED", "REJECTED", "WITHDRAWN"]
    assert revs[2]["count"] == 2 and revs[5]["count"] == 2
    # stale expected revision -> conflict
    out = review(admin, world.round.id, [{"op_id": u(), "kind": "PENALTY_REOPEN", "target": {"penalty_event_id": ev},
                                          "expected_revision_no": 1, "reason": "x"}]).json()["results"][0]
    assert out["outcome"] == "CONFLICT" and out["current"]["revision_no"] == 6
    queue = admin.get(f"/api/rounds/{world.round.id}/penalty-events", params={"status": "WITHDRAWN"}).json()
    assert queue["total"] == 1 and queue["items"][0]["penalty_code"] == "MISS_TOUCH"


def test_confirm_without_rule_rejected(admin, world, db):
    pt = _penalty_setup(db, world, with_rule=False)
    e = world.enrollments[0]
    r = send(admin, world.session.id, [{"op_id": u(), "kind": "PENALTY_PROPOSE", "target": {"enrollment_id": e.id},
                                        "penalty": {"penalty_type_id": pt.id, "count": 1}}]).json()["results"][0]
    out = review(admin, world.round.id, [{"op_id": u(), "kind": "PENALTY_CONFIRM",
                                          "target": {"penalty_event_id": r["penalty_event_id"]},
                                          "expected_revision_no": 1}]).json()["results"][0]
    assert out["outcome"] == "REJECTED" and out["code"] == "CONFIG_INCOMPLETE"
    assert count(db, PenaltyEventRevision) == 1


def test_count_over_max_rejected(admin, world, db):
    pt = _penalty_setup(db, world)
    r = send(admin, world.session.id, [{"op_id": u(), "kind": "PENALTY_PROPOSE",
                                        "target": {"enrollment_id": world.enrollments[0].id, "task_id": world.tasks["SR"].id},
                                        "penalty": {"penalty_type_id": pt.id, "count": 4}}]).json()["results"][0]
    assert r["code"] == "VALUE_OUT_OF_RANGE"


def test_confirm_bumps_generation(admin, world, db):
    pt = _penalty_setup(db, world)
    r = send(admin, world.session.id, [{"op_id": u(), "kind": "PENALTY_PROPOSE",
                                        "target": {"enrollment_id": world.enrollments[0].id, "task_id": world.tasks["SR"].id},
                                        "penalty": {"penalty_type_id": pt.id, "count": 1}}]).json()["results"][0]
    db.expire_all()
    g0 = db.get(Round, world.round.id).data_generation
    review(admin, world.round.id, [{"op_id": u(), "kind": "PENALTY_CONFIRM",
                                    "target": {"penalty_event_id": r["penalty_event_id"]}, "expected_revision_no": 1}])
    db.expire_all()
    assert db.get(Round, world.round.id).data_generation == g0 + 1


def test_review_scope_by_category(as_user, world, db):
    pt = _penalty_setup(db, world)
    admin = as_user("SUPER_ADMIN")
    e = world.enrollments[0]  # male KSV
    r = send(admin, world.session.id, [{"op_id": u(), "kind": "PENALTY_PROPOSE", "target": {"enrollment_id": e.id},
                                        "penalty": {"penalty_type_id": pt.id}}]).json()["results"][0]
    female = world.categories["FEMALE_KSV"].id
    coach = as_user("COACH", scopes=[{"edition_id": world.edition.id, "category_id": female}])
    out = review(coach, world.round.id, [{"op_id": u(), "kind": "PENALTY_REJECT", "reason": "no",
                                          "target": {"penalty_event_id": r["penalty_event_id"]}}]).json()["results"][0]
    assert out["code"] == "OUT_OF_SCOPE"
    assert coach.get(f"/api/rounds/{world.round.id}/penalty-events").json()["total"] == 0


def test_remark_revisions(admin, world, db):
    e = world.enrollments[0]
    r = send(admin, world.session.id, [{"op_id": u(), "kind": "REMARK_ADD", "target": {"enrollment_id": e.id},
                                        "remark": {"kind": "TECHNICAL", "body": "INSIDE CONE(VD)"}}]).json()["results"][0]
    rid = r["remark_id"]
    send(admin, world.session.id, [{"op_id": u(), "kind": "REMARK_EDIT", "target": {"remark_id": rid},
                                    "expected_revision_no": 1, "remark": {"body": "INSIDE CONE (VD) x2"}}])
    send(admin, world.session.id, [{"op_id": u(), "kind": "REMARK_WITHDRAW", "target": {"remark_id": rid},
                                    "expected_revision_no": 2}])
    revs = admin.get(f"/api/remarks/{rid}/revisions").json()["revisions"]
    assert [x["action"] for x in revs] == ["ADD", "EDIT", "WITHDRAW"]
    assert revs[1]["kind"] == "TECHNICAL" and revs[2]["status_after"] == "WITHDRAWN"
    assert admin.get(f"/api/rounds/{world.round.id}/remarks").json() == []
    assert count(db, RemarkRevision) == 3


def test_concurrent_duplicate_op_id_recovers(admin, world, db, monkeypatch):
    """Simulate the other connection committing the same op_id between our ledger read and insert."""
    from app.domains.entry import ops as ops_mod

    t, e = world.tasks["M60"], world.enrollments[0]
    op = result_op(t.id, e.id, "7.37")
    first = send(admin, world.session.id, [op]).json()["results"][0]  # "other connection" result
    assert first["outcome"] == "APPLIED"

    real_select = ops_mod.select
    calls = {"n": 0}

    def blind_select(*a, **kw):  # first ledger read misses the committed row -> insert hits the PK
        stmt = real_select(*a, **kw)
        if a and a[0] is SyncOperation and calls["n"] == 0:
            calls["n"] += 1
            return stmt.where(SyncOperation.op_id == "none")
        return stmt

    monkeypatch.setattr(ops_mod, "select", blind_select)
    second = send(admin, world.session.id, [op, result_op(world.tasks["SR"].id, e.id, "13.1")])
    assert second.status_code == 200, second.text
    res = second.json()["results"]
    assert res[0]["replayed"] is True and res[0]["version_no"] == first["version_no"]
    assert res[1]["outcome"] == "APPLIED"
    assert count(db, TaskResultVersion) == 2


@pytest.mark.parametrize("status", ["DRAFT"])
def test_draft_round_not_open(admin, world, db, status):
    db.get(Round, world.round.id).status = status
    db.commit()
    r = send(admin, world.session.id, [result_op(world.tasks["M60"].id, world.enrollments[0].id, "7")])
    assert r.status_code == 409 and r.json()["code"] == "ROUND_NOT_OPEN"
    assert Task
