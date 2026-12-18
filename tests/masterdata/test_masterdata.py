"""Master data: editions, categories, venues, universities/colleges/aliases, participants, QR, W7, ID cards."""
from __future__ import annotations

from sqlalchemy import select

from app.models import Enrollment, Participant, Round, RoundApproval, RoundParticipant
from app.services.common import norm


# ------------------------------------------------------------------------------ editions
def test_edition_crud_and_lifecycle(admin):
    r = admin.post("/api/editions", json={"season_no": 7, "name": "Laksh Season-7", "year": 2027})
    assert r.status_code == 201, r.text
    ed = r.json()
    assert ed["status"] == "DRAFT" and ed["reg_prefix"] == "L6"
    cats = admin.get(f"/api/editions/{ed['id']}/categories").json()
    assert len(cats) == 4
    assert admin.post("/api/editions", json={"season_no": 7, "name": "Dup", "year": 2027}).status_code == 409
    r = admin.patch(f"/api/editions/{ed['id']}", json={"name": "Season Seven", "reg_prefix": "l7",
                                                      "row_version": ed["row_version"]})
    assert r.status_code == 200 and r.json()["reg_prefix"] == "L7"
    assert admin.patch(f"/api/editions/{ed['id']}", json={"name": "X x", "row_version": 1}).status_code == 409
    assert admin.post(f"/api/editions/{ed['id']}/activate").status_code == 200
    assert admin.post(f"/api/editions/{ed['id']}/complete").status_code == 200
    assert admin.post(f"/api/editions/{ed['id']}/archive").status_code == 200
    r = admin.patch(f"/api/editions/{ed['id']}", json={"name": "Nope nope"})
    assert r.status_code == 409 and r.json()["code"] == "INVALID_STATE"


def test_single_active_edition(admin, world):
    ed = admin.post("/api/editions", json={"season_no": 8, "name": "S8", "year": 2028}).json()
    r = admin.post(f"/api/editions/{ed['id']}/activate")
    assert r.status_code == 409


def test_categories_frozen_with_enrollments(admin, world):
    cats = admin.get(f"/api/editions/{world.edition.id}/categories").json()
    c = cats[0]
    r = admin.put(f"/api/editions/{world.edition.id}/categories",
                  json={"categories": [{"id": c["id"], "name": "Men KSV"}]})
    assert r.status_code == 200 and r.json()[0]["name"] == "Men KSV"
    r = admin.put(f"/api/editions/{world.edition.id}/categories",
                  json={"categories": [{"id": c["id"], "gender": "F" if c["gender"] == "M" else "M"}]})
    assert r.status_code == 422


def test_edition_permissions(as_user):
    coach = as_user("COACH")
    assert coach.post("/api/editions", json={"season_no": 9, "name": "S9", "year": 2029}).status_code == 403
    assert coach.get("/api/editions").status_code == 200


def test_venues(admin):
    r = admin.post("/api/venues", json={"name": "Kadi", "address": "Kadi campus"})
    assert r.status_code == 201
    vid = r.json()["id"]
    assert admin.post("/api/venues", json={"name": " kadi "}).status_code == 409
    assert admin.patch(f"/api/venues/{vid}", json={"address": "Main ground"}).json()["address"] == "Main ground"
    assert admin.delete(f"/api/venues/{vid}").status_code == 200
    assert all(v["id"] != vid for v in admin.get("/api/venues").json()["items"])
    assert admin.post("/api/venues", json={"name": "Kadi"}).status_code == 201  # restored


# ------------------------------------------------------------------------------ colleges
def test_universities_colleges_aliases(admin, db):
    u = admin.post("/api/universities", json={"name": "Kadi Sarva Vishwavidyalaya", "is_ksv": True}).json()
    assert admin.post("/api/universities", json={"name": "kadi  sarva vishwavidyalaya"}).status_code == 409
    c = admin.post("/api/colleges", json={"university_id": u["id"], "name": "LDRP-ITR"}).json()
    assert c["is_ksv"] is True
    r = admin.post(f"/api/colleges/{c['id']}/aliases", json={"alias": "LDRP\xa0 ITR"})
    assert r.status_code == 201 and r.json()["aliases"][0]["alias"] == "LDRP ITR"
    assert admin.post(f"/api/colleges/{c['id']}/aliases", json={"alias": "ldrp itr"}).status_code == 409
    from app.domains.colleges.service import resolve_college

    assert resolve_college(db, " ldrp itr ").id == c["id"]
    assert resolve_college(db, "LDRP-ITR").id == c["id"]
    assert resolve_college(db, "unknown") is None
    items = admin.get("/api/colleges", params={"q": "ldrp itr"}).json()["items"]
    assert [x["id"] for x in items] == [c["id"]]
    aid = r.json()["aliases"][0]["id"]
    assert admin.delete(f"/api/college-aliases/{aid}").status_code == 200


def test_masterdata_permission(as_user):
    viewer = as_user("RESULT_VIEWER")
    assert viewer.post("/api/universities", json={"name": "X University"}).status_code == 403


def test_recategorise_moves_and_invalidates(admin, world, db, as_user):
    coord = as_user("EVENT_COORDINATOR")
    uni_id = world.other_college.university_id
    # flip non-KSV university to KSV; participants are not moved automatically
    admin.patch(f"/api/universities/{uni_id}", json={"is_ksv": True})
    r = coord.post(f"/api/colleges/{world.other_college.id}/recategorise", json={"reason": "University reclassified"})
    assert r.status_code == 403  # coordinator lacks rounds.reopen
    world.round.status = "APPROVED"
    db.add(RoundApproval(round_id=world.round.id, action="APPROVED", rule_version=1, calc_generation=0))
    db.commit()
    r = admin.post(f"/api/colleges/{world.other_college.id}/recategorise", json={"reason": "University reclassified"})
    assert r.status_code == 200 and r.json()["moved"] == 2
    db.expire_all()
    rnd = db.get(Round, world.round.id)
    assert rnd.status == "UNDER_REVIEW"
    actions = [a.action for a in db.scalars(select(RoundApproval).where(RoundApproval.round_id == rnd.id))]
    assert "INVALIDATED" in actions
    cats = {c.id: c for c in world.categories.values()}
    for e in db.scalars(select(Enrollment).where(Enrollment.college_id == world.other_college.id)):
        assert cats[e.category_id].affiliation == "KSV"


# ---------------------------------------------------------------------------- participants
def _new(admin, world, name="Riya Sharma", gender="F", **kw):
    body = {"edition_id": world.edition.id, "full_name": name, "gender": gender,
            "college_id": world.ksv_college.id, "phone": "9999900000", "email": "riya@example.org", **kw}
    return admin.post("/api/participants", json=body)


def test_create_participant_reg_no_category_and_seed(admin, world, db):
    r = _new(admin, world)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["registration_no"] == "L6-0007"  # world already has L6-0001..0006
    assert p["category_code"] == "FEMALE_KSV" and len(p["qr_token"]) == 22
    assert p["phone"] == "9999900000"
    rp = db.scalar(select(RoundParticipant).where(RoundParticipant.enrollment_id == p["id"]))
    assert rp.status == "ELIGIBLE" and rp.round_id == world.round.id
    r = _new(admin, world, name="Non Ksv Lad", gender="M", college_id=world.other_college.id)
    assert r.json()["category_code"] == "MALE_NON_KSV"
    assert r.json()["registration_no"] == "L6-0008"


def test_duplicate_detection(admin, world):
    assert _new(admin, world).status_code == 201
    r = _new(admin, world, name="  riya   SHARMA ")
    assert r.status_code == 409 and r.json()["code"] == "DUPLICATE_PARTICIPANT"
    assert _new(admin, world, name="Riya Sharma", confirm_duplicate=True).status_code == 201
    r = _new(admin, world, name="Someone Else", registration_no="L6-0001")
    assert r.status_code == 409


def test_list_search_and_contact_masking(admin, world, as_user):
    _new(admin, world)
    res = admin.get("/api/participants", params={"edition_id": world.edition.id, "q": "riy"}).json()
    assert res["total"] == 1 and res["items"][0]["phone"] == "9999900000"
    viewer = as_user("RESULT_VIEWER")
    res = viewer.get("/api/participants", params={"edition_id": world.edition.id, "q": "riya"}).json()
    assert res["total"] == 1 and "phone" not in res["items"][0] and "email" not in res["items"][0]
    res = admin.get("/api/participants", params={"edition_id": world.edition.id, "q": "L6-000"}).json()
    assert res["total"] == 7
    cat = world.categories["FEMALE_KSV"].id
    res = admin.get("/api/participants", params={"edition_id": world.edition.id, "category": cat}).json()
    assert all(i["category_id"] == cat for i in res["items"])


def test_scoped_operator_sees_only_session(admin, world, as_user, db):
    _new(admin, world)  # not assigned to the session
    op = as_user("SCORE_ENTRY", scopes=[{"edition_id": world.edition.id, "round_id": world.round.id,
                                         "session_id": world.session.id}])
    res = op.get("/api/participants", params={"edition_id": world.edition.id}).json()
    assert res["total"] == 6
    outside = db.scalar(select(Enrollment).where(Enrollment.registration_no == "L6-0007"))
    assert op.get(f"/api/participants/{outside.id}").status_code == 403
    nobody = as_user("SCORE_ENTRY")
    assert nobody.get("/api/participants", params={"edition_id": world.edition.id}).json()["total"] == 0


def test_patch_participant(admin, world, db):
    e = world.enrollments[0]
    r = admin.patch(f"/api/participants/{e.id}", json={"full_name": "Aarav K Patel", "row_version": e.row_version})
    assert r.status_code == 200 and r.json()["full_name"] == "Aarav K Patel"
    assert db.get(Participant, e.participant_id).name_norm == norm("Aarav K Patel")
    r = admin.patch(f"/api/participants/{e.id}", json={"college_id": world.other_college.id})
    assert r.status_code == 200 and r.json()["category_code"] == "MALE_NON_KSV"
    assert admin.patch(f"/api/participants/{e.id}", json={"full_name": "Z z", "row_version": 1}).status_code == 409


def test_qr_lookup_and_history(admin, world):
    e = world.enrollments[0]
    r = admin.get(f"/api/enrollments/by-qr/{e.qr_token}")
    assert r.status_code == 200 and r.json()["id"] == e.id
    assert admin.get("/api/enrollments/by-qr/doesnotexist").status_code == 404
    h = admin.get(f"/api/participants/{e.id}/history").json()
    assert h["detail"] is True and h["rounds"][0]["round_code"] == "BT"
    assert h["rounds"][0]["session"]["sr_no"] == 1 and h["rounds"][0]["results"] == []


def test_withdraw_invalidates_approval_and_reinstate(admin, world, db):
    e = world.enrollments[1]
    world.round.status = "APPROVED"
    db.add(RoundApproval(round_id=world.round.id, action="APPROVED", rule_version=1, calc_generation=0))
    db.commit()
    gen = world.round.data_generation
    r = admin.post(f"/api/enrollments/{e.id}/withdraw", json={"reason": "Injured before event"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "WITHDRAWN" and r.json()["affected_rounds"] == [world.round.id]
    db.expire_all()
    rnd = db.get(Round, world.round.id)
    assert rnd.status == "UNDER_REVIEW" and rnd.data_generation == gen + 1
    rp = db.scalar(select(RoundParticipant).where(RoundParticipant.enrollment_id == e.id))
    assert rp.status == "WITHDRAWN"
    assert admin.post(f"/api/enrollments/{e.id}/withdraw", json={"reason": "again"}).status_code == 409
    r = admin.post(f"/api/enrollments/{e.id}/reinstate", json={"reason": "Recovered"})
    assert r.status_code == 200 and r.json()["status"] == "ACTIVE"
    db.expire_all()
    assert db.scalar(select(RoundParticipant).where(RoundParticipant.enrollment_id == e.id)).status == "ELIGIBLE"
    r = admin.post(f"/api/enrollments/{e.id}/disqualify", json={"reason": "Doping"})
    assert r.json()["status"] == "DISQUALIFIED"
    audit = admin.get("/api/audit", params={"entity": "enrollment", "entity_id": str(e.id)}).json()
    assert {a["action"] for a in audit["items"]} >= {"WITHDRAW", "REINSTATE", "DISQUALIFY"}


def test_locked_round_not_changed_by_withdraw(admin, world, db):
    world.round.status = "LOCKED"
    db.commit()
    e = world.enrollments[2]
    r = admin.post(f"/api/enrollments/{e.id}/withdraw", json={"reason": "Left the university"})
    assert r.json()["locked_rounds_unchanged"] == [world.round.id]
    db.expire_all()
    assert db.scalar(select(RoundParticipant).where(RoundParticipant.enrollment_id == e.id)).status == "ELIGIBLE"


def test_status_change_permission(as_user, world):
    coach = as_user("COACH")
    r = coach.post(f"/api/enrollments/{world.enrollments[0].id}/withdraw", json={"reason": "nope nope"})
    assert r.status_code == 403


def test_id_cards_pdf(admin, world):
    r = admin.get(f"/api/editions/{world.edition.id}/id-cards.pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF")
    cat = world.categories["MALE_KSV"].id
    r = admin.get(f"/api/editions/{world.edition.id}/id-cards.pdf", params={"category": cat})
    assert r.content.startswith(b"%PDF")
