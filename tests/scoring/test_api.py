"""Scoring + qualification API tests (SQLite). Results/penalties are written directly (tests/scoring/helpers.py)."""
from __future__ import annotations

from sqlalchemy import select

from app.domains.scoring import service as sv
from app.domains.scoring.config_check import round_readiness
from app.models import QualificationDecision, Round, RoundParticipant
from app.services.common import bump_data
from tests.factories import add_participant
from tests.scoring.helpers import add_rule, confirmed_penalty, penalty_type, set_cutoff, set_result, set_times

# world: e0 M/KSV, e1 F/KSV, e2 M/KSV, e3 F/KSV, e4 M/NON_KSV, e5 F/NON_KSV
TIMES = [("7.37", "12.78", "11.72"), ("8.19", "13.56", "14.76"), ("8.22", "13.15", "13.72"),
         ("7.43", "12.22", "12.10"), ("8.00", "13.12", "13.60"), ("7.50", "12.65", "13.18")]


def fill(db, w, times=TIMES):
    for e, t in zip(w.enrollments, times, strict=False):
        set_times(db, w, e, *t)


def cat(w, code):
    return w.categories[code].id


def under_review(db, w):
    r = db.get(Round, w.round.id)
    r.status = "UNDER_REVIEW"
    db.commit()


def all_cutoffs(admin, w, n=1, policy="MANUAL"):
    for c in w.categories.values():
        r = admin.put(f"/api/rounds/{w.round.id}/categories/{c.id}/config",
                      json={"qualify_count": n, "cutoff_tie_policy": policy})
        assert r.status_code == 200, r.text


def test_recalculate_and_rankings(admin, db, world):
    fill(db, world)
    r = admin.post(f"/api/rounds/{world.round.id}/recalculate")
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["stale"] is False and st["counts"]["RANKED"] == 6
    view = admin.get(f"/api/rounds/{world.round.id}/rankings", params={"category_id": cat(world, "MALE_KSV")}).json()
    c = view["categories"][0]
    assert [(x["rank"], x["final"]) for x in c["ranked"]] == [(1, "31.87"), (2, "35.09")]
    assert c["ranked"][0]["unit"] == "SECONDS" and c["ranked"][0]["time_penalty_seconds"] is None
    m60 = str(world.tasks["M60"].id)
    assert c["ranked"][0]["tasks"][m60]["raw"] == "7.37"
    set_result(db, world, world.enrollments[0], "M60", "7.40")
    assert admin.get(f"/api/rounds/{world.round.id}/calc-status").json()["stale"] is True
    ex = admin.get(f"/api/rounds/{world.round.id}/rankings/{world.enrollments[0].id}/explain").json()
    assert ex["evaluation"]["final"] == "31.9" and ex["stale"] is True


def test_profiles_versioned_and_validated(admin, db, world):
    t = world.tasks
    good = {"result_unit": "SECONDS", "result_better": "LOWER", "aggregate": "SUM",
            "ranking_task_ids": [t["M60"].id, t["SR"].id, t["VD"].id],
            "tiebreak": [{"type": "task", "task_id": t["M60"].id}]}
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json=good)
    assert r.status_code == 201, r.text
    assert r.json()["profile"]["version"] == 2
    bad = {**good, "ranking_task_ids": [t["M60"].id, t["SITUP"].id]}
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json=bad)
    assert r.status_code == 422  # SITUP: REPS in a SECONDS sum (and not marked counts_toward_rank)
    assert {d["code"] for d in r.json()["details"]} == {"VALIDATION_FAILED", "EXPRESSION_TYPE_ERROR"}
    expr = {**good, "aggregate": "EXPRESSION", "expression": "M60 * SR"}
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json=expr)
    assert r.status_code == 422 and r.json()["code"] == "EXPRESSION_TYPE_ERROR"
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json={**good, "incomplete_policy": "EXCLUDE"})
    assert r.status_code == 409 and r.json()["code"] == "CONFIG_INCOMPLETE"
    fill(db, world)
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json=good)
    assert r.status_code == 400 and "reason" in r.json()["message"]
    r = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles", json={**good, "reason": "add tie-break"})
    assert r.status_code == 201
    lst = admin.get(f"/api/rounds/{world.round.id}/scoring-profiles").json()
    assert lst["current"]["version"] == 3 and len(lst["versions"]) == 3
    v = admin.post(f"/api/rounds/{world.round.id}/scoring-profiles/validate",
                   json={"samples": [{"values": {"M60": "7.75", "SR": "13.10", "VD": "13.44"}}]}).json()
    assert v["valid"] and v["dry_run"][0]["final"] == "34.29"


def test_penalty_rules_unit_checked_and_applied(admin, db, world):
    pt = penalty_type(db, world, "MISS_TOUCH", "ADD_TIME", "SECONDS")
    url = f"/api/rounds/{world.round.id}/penalty-rules"
    r = admin.post(url, json={"rules": [{"penalty_type_id": pt.id, "target": "TASK",
                                         "task_id": world.tasks["SITUP"].id, "value": "1"}]})
    assert r.status_code == 422 and r.json()["code"] == "INCOMPATIBLE_PENALTY_UNIT"
    r = admin.post(url, json={"rules": [{"penalty_type_id": pt.id, "target": "TASK",
                                         "task_id": world.tasks["SR"].id, "value": "-1"}]})
    assert r.status_code == 400
    # saving without a value is allowed, but the round is not ready to open
    r = admin.post(url, json={"rules": [{"penalty_type_id": pt.id, "target": "TASK", "task_id": world.tasks["SR"].id}]})
    assert r.status_code == 201
    assert any(i["code"] == "CONFIG_INCOMPLETE" for i in round_readiness(db, db.get(Round, world.round.id)))
    r = admin.post(url, json={"rules": [{"penalty_type_id": pt.id, "target": "TASK", "task_id": world.tasks["SR"].id,
                                         "value": "0.5"}]})
    assert r.status_code == 201, r.text
    db.expire_all()
    assert round_readiness(db, db.get(Round, world.round.id)) == []
    fill(db, world)
    confirmed_penalty(db, world, world.enrollments[0], pt, "SR", count=2)
    assert admin.post(f"/api/rounds/{world.round.id}/recalculate").status_code == 200
    c = admin.get(f"/api/rounds/{world.round.id}/rankings", params={"category_id": cat(world, "MALE_KSV")}).json()
    row = next(x for x in c["categories"][0]["ranked"] if x["enrollment_id"] == world.enrollments[0].id)
    assert row["raw_total"] == "31.87" and row["time_penalty_seconds"] == "1" and row["final"] == "32.87"
    # empty rule set is a valid current set
    r = admin.post(url, json={"rules": [], "reason": "penalties withdrawn"})
    assert r.status_code == 201
    assert admin.get(url).json()["rules"] == []


def test_readiness_without_profile(db, world):
    from app.models import Round as R

    r2 = R(edition_id=world.edition.id, seq=2, code="R1", name="Round 1", kind="ELIMINATION", status="DRAFT")
    db.add(r2)
    db.commit()
    codes = {i["code"] for i in round_readiness(db, r2)}
    assert {"PROFILE_MISSING", "NO_TASKS"} <= codes


def test_full_qualification_flow(admin, db, world):
    fill(db, world)
    all_cutoffs(admin, world, n=1)
    under_review(db, world)
    rid = world.round.id
    r = admin.post(f"/api/rounds/{rid}/categories/{cat(world, 'MALE_KSV')}/approve")
    assert r.status_code == 409 and r.json()["code"] == "CALC_STALE"
    admin.post(f"/api/rounds/{rid}/recalculate")
    for code in ("MALE_KSV", "FEMALE_KSV", "MALE_NON_KSV"):
        r = admin.post(f"/api/rounds/{rid}/categories/{cat(world, code)}/approve")
        assert r.status_code == 200, r.text
        assert r.json()["round_status"] == "UNDER_REVIEW"
    assert admin.post(f"/api/rounds/{rid}/lock").json()["code"] == "INVALID_STATE"
    r = admin.post(f"/api/rounds/{rid}/categories/{cat(world, 'FEMALE_NON_KSV')}/approve")
    assert r.json()["round_status"] == "APPROVED"
    r = admin.post(f"/api/rounds/{rid}/lock")
    assert r.status_code == 200, r.text
    assert r.json()["counts"] == {"QUALIFIED": 4, "ELIMINATED": 2, "HELD": 0}
    db.expire_all()
    statuses = {rp.enrollment_id: rp.status for rp in db.scalars(select(RoundParticipant).where(
        RoundParticipant.round_id == rid))}
    assert statuses[world.enrollments[0].id] == "QUALIFIED" and statuses[world.enrollments[2].id] == "ELIMINATED"
    # promotion needs a next round, then is idempotent
    assert admin.post(f"/api/rounds/{rid}/promote").status_code == 422
    db.add(Round(edition_id=world.edition.id, seq=2, code="R1", name="Round 1", kind="ELIMINATION", status="DRAFT"))
    db.commit()
    first = admin.post(f"/api/rounds/{rid}/promote").json()
    second = admin.post(f"/api/rounds/{rid}/promote").json()
    assert first["added"] == 4 and second["added"] == 0 and second["already_present"] == 4
    hist = admin.get(f"/api/rounds/{rid}/approvals").json()["items"]
    assert hist[0]["action"] == "LOCKED"
    # locked round refuses recalculation; reopen flags downstream rows
    assert admin.post(f"/api/rounds/{rid}/recalculate").json()["code"] == "ROUND_LOCKED"
    r = admin.post(f"/api/rounds/{rid}/reopen", json={"reason": "timing error on SR"})
    assert r.status_code == 200 and r.json()["round_status"] == "UNDER_REVIEW"
    assert len(r.json()["downstream"]) == 4
    # re-approval needed; old approvals no longer valid
    view = admin.get(f"/api/rounds/{rid}/rankings").json()
    assert not any(c["approval"]["approved"] for c in view["categories"])


def test_tie_at_cut_manual_and_include_all(admin, db, world):
    times = list(TIMES)
    times[2] = ("7.37", "12.78", "11.72")  # e2 ties e0 (both MALE_KSV, 31.87)
    fill(db, world, times)
    all_cutoffs(admin, world, n=1)
    under_review(db, world)
    rid, mk = world.round.id, cat(world, "MALE_KSV")
    admin.post(f"/api/rounds/{rid}/recalculate")
    c = admin.get(f"/api/rounds/{rid}/rankings", params={"category_id": mk}).json()["categories"][0]
    assert c["ties_at_cut"] == 2 and {x["rank"] for x in c["ranked"]} == {1}
    r = admin.post(f"/api/rounds/{rid}/categories/{mk}/approve")
    assert r.status_code == 409 and r.json()["code"] == "TIE_AT_CUTOFF"
    r = admin.post(f"/api/rounds/{rid}/categories/{mk}/resolve-ties", json={"decisions": [
        {"enrollment_id": world.enrollments[0].id, "decision": "QUALIFIED", "reason": "better 60M on re-run"},
        {"enrollment_id": world.enrollments[2].id, "decision": "ELIMINATED", "reason": "coach decision"}]})
    assert r.status_code == 200 and r.json()["blockers"] == []
    assert admin.post(f"/api/rounds/{rid}/categories/{mk}/approve").status_code == 200
    # resolutions only cover ties
    r = admin.post(f"/api/rounds/{rid}/categories/{cat(world, 'FEMALE_KSV')}/resolve-ties", json={"decisions": [
        {"enrollment_id": world.enrollments[1].id, "decision": "QUALIFIED", "reason": "nope"}]})
    assert r.status_code == 422
    # INCLUDE_ALL qualifies everyone tied (after reject + config change)
    admin.post(f"/api/rounds/{rid}/categories/{mk}/reject", json={"reason": "use include-all"})
    admin.put(f"/api/rounds/{rid}/categories/{mk}/config", json={"qualify_count": 1, "cutoff_tie_policy": "INCLUDE_ALL"})
    admin.post(f"/api/rounds/{rid}/recalculate")
    prev = admin.get(f"/api/rounds/{rid}/categories/{mk}/decisions").json()
    assert prev["blockers"] == [] and sum(d["decision"] == "QUALIFIED" for d in prev["decisions"]) == 2


def test_three_tied_strict_n(admin, db, world):
    extra = add_participant(db, world, "Third Tie", gender="M", ksv=True)
    db.commit()
    fill(db, world, [("7.37", "12.78", "11.72")] * 3 + list(TIMES[3:]))
    set_times(db, world, extra, "7.37", "12.78", "11.72")
    all_cutoffs(admin, world, n=2, policy="STRICT_N")
    under_review(db, world)
    rid, mk = world.round.id, cat(world, "MALE_KSV")
    admin.post(f"/api/rounds/{rid}/recalculate")
    c = admin.get(f"/api/rounds/{rid}/rankings", params={"category_id": mk}).json()["categories"][0]
    tied = [x for x in c["ranked"] if x["provisional"] == "TIE_AT_CUT"]
    assert {x["enrollment_id"] for x in tied} == {world.enrollments[0].id, world.enrollments[2].id, extra.id}
    assert admin.post(f"/api/rounds/{rid}/categories/{mk}/approve").json()["code"] == "TIE_AT_CUTOFF"
    # STRICT_N: resolutions must give exactly N=2 qualifiers
    dec = [{"enrollment_id": e, "decision": "QUALIFIED", "reason": "coach pick"} for e in
           (world.enrollments[0].id, world.enrollments[2].id, extra.id)]
    r = admin.post(f"/api/rounds/{rid}/categories/{mk}/resolve-ties", json={"decisions": dec})
    assert r.json()["blockers"][0]["code"] == "TIE_AT_CUTOFF"
    dec[2]["decision"] = "ELIMINATED"
    r = admin.post(f"/api/rounds/{rid}/categories/{mk}/resolve-ties", json={"decisions": dec})
    assert r.json()["blockers"] == []


def test_invalidation_on_late_change(admin, db, world):
    fill(db, world)
    all_cutoffs(admin, world, n=1)
    under_review(db, world)
    rid, mk = world.round.id, cat(world, "MALE_KSV")
    admin.post(f"/api/rounds/{rid}/recalculate")
    assert admin.post(f"/api/rounds/{rid}/categories/{mk}/approve").status_code == 200
    r = db.get(Round, rid)
    db.refresh(r)
    bump_data(db, r, None, "late correction")
    db.commit()
    assert sv.approval_state(db, r) == {}
    assert admin.post(f"/api/rounds/{rid}/categories/{mk}/approve").json()["code"] == "CALC_STALE"


def test_incomplete_held_needs_coach_decision(admin, db, world):
    fill(db, world)
    set_result(db, world, world.enrollments[0], "SR", status="FOUL")
    all_cutoffs(admin, world, n=1)
    under_review(db, world)
    rid, mk = world.round.id, cat(world, "MALE_KSV")
    admin.post(f"/api/rounds/{rid}/recalculate")
    c = admin.get(f"/api/rounds/{rid}/rankings", params={"category_id": mk}).json()["categories"][0]
    assert c["incomplete"][0]["enrollment_id"] == world.enrollments[0].id
    assert c["ranked"][0]["provisional"] == "IN"  # e2 is now first
    r = admin.post(f"/api/rounds/{rid}/categories/{mk}/approve")
    assert r.status_code == 422 and r.json()["details"][0]["code"] == "HELD_UNRESOLVED"
    admin.post(f"/api/rounds/{rid}/categories/{mk}/resolve-ties", json={"decisions": [
        {"enrollment_id": world.enrollments[0].id, "decision": "ELIMINATED", "reason": "did not re-test"}]})
    assert admin.post(f"/api/rounds/{rid}/categories/{mk}/approve").status_code == 200


def test_proposed_penalties_block_approval(admin, db, world):
    pt = penalty_type(db, world, "MISS", "ADD_TIME", "SECONDS")
    add_rule(db, world, pt, task_code="SR", value="0.5")
    fill(db, world)
    confirmed_penalty(db, world, world.enrollments[0], pt, "SR", status="PROPOSED")
    all_cutoffs(admin, world, n=1)
    under_review(db, world)
    admin.post(f"/api/rounds/{world.round.id}/recalculate")
    r = admin.post(f"/api/rounds/{world.round.id}/categories/{cat(world, 'MALE_KSV')}/approve")
    assert r.status_code == 422 and r.json()["details"][0]["code"] == "PENALTIES_PENDING"


def test_override_supersedes_decision(admin, db, world):
    test_full_qualification_flow(admin, db, world)  # ends reopened (UNDER_REVIEW)
    rp = db.scalar(select(RoundParticipant).where(RoundParticipant.round_id == world.round.id,
                                                  RoundParticipant.enrollment_id == world.enrollments[2].id))
    r = admin.post(f"/api/round-participants/{rp.id}/override", json={"status": "QUALIFIED", "reason": "appeal upheld"})
    assert r.status_code == 200 and r.json()["status"] == "QUALIFIED"
    qds = db.scalars(select(QualificationDecision).where(QualificationDecision.enrollment_id == world.enrollments[2].id)
                     .order_by(QualificationDecision.id)).all()
    assert qds[-1].basis == "OVERRIDE" and qds[0].superseded_by == qds[-1].id
    assert admin.post(f"/api/round-participants/{rp.id}/override", json={"status": "QUALIFIED"}).status_code == 400


def test_permissions(as_user, admin, db, world):
    fill(db, world)
    viewer = as_user("RESULT_VIEWER")
    assert viewer.post(f"/api/rounds/{world.round.id}/recalculate").status_code == 403
    assert viewer.get(f"/api/rounds/{world.round.id}/rankings").status_code == 200
    coach = as_user("COACH", scopes=[{"edition_id": world.edition.id, "category_id": cat(world, "FEMALE_KSV")}])
    r = coach.put(f"/api/rounds/{world.round.id}/categories/{cat(world, 'MALE_KSV')}/config",
                  json={"qualify_count": 1, "cutoff_tie_policy": "MANUAL"})
    assert r.status_code == 403 and r.json()["code"] == "OUT_OF_SCOPE"
    r = coach.put(f"/api/rounds/{world.round.id}/categories/{cat(world, 'FEMALE_KSV')}/config",
                  json={"qualify_count": 1, "cutoff_tie_policy": "MANUAL"})
    assert r.status_code == 200
    assert coach.post(f"/api/rounds/{world.round.id}/lock").status_code == 403
