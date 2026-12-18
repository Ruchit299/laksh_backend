"""Regression tests (final verification round): whitespace-only text, future DOB, bad email, bad timezone."""
from __future__ import annotations

import pytest


@pytest.mark.parametrize("path,body", [
    ("/api/universities", {"name": "   "}),
    ("/api/venues", {"name": "   "}),
    ("/api/editions", {"season_no": 40, "name": "   ", "year": 2040}),
])
def test_whitespace_only_names_rejected(admin, path, body):
    r = admin.post(path, json=body)
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "VALIDATION_FAILED"


def test_whitespace_only_college_alias_participant_and_reason_rejected(admin, world):
    uni = admin.post("/api/universities", json={"name": "Whitespace Uni"}).json()
    assert admin.post("/api/colleges", json={"university_id": uni["id"], "name": "   "}).status_code == 400
    col = admin.post("/api/colleges", json={"university_id": uni["id"], "name": "Real College"}).json()
    assert admin.post(f"/api/colleges/{col['id']}/aliases", json={"alias": "   "}).status_code == 400
    body = {"edition_id": world.edition.id, "full_name": "   ", "gender": "M", "college_id": col["id"]}
    assert admin.post("/api/participants", json=body).status_code == 400
    assert admin.post(f"/api/colleges/{col['id']}/recategorise", json={"reason": "     "}).status_code == 400


def test_name_is_trimmed_when_stored(admin):
    r = admin.post("/api/universities", json={"name": "  Trim Uni  "})
    assert r.status_code == 201 and r.json()["name"] == "Trim Uni"


def _participant(world, **kw):
    return {"edition_id": world.edition.id, "full_name": "Valid Person", "gender": "M",
            "college_id": world.other_college.id, "confirm_duplicate": True, **kw}


def test_participant_email_and_dob_validated(admin, world):
    assert admin.post("/api/participants", json=_participant(world, email="nope")).status_code == 400
    assert admin.post("/api/participants", json=_participant(world, email="a@b")).status_code == 400
    assert admin.post("/api/participants", json=_participant(world, dob="2999-01-01")).status_code == 400
    ok = admin.post("/api/participants", json=_participant(world, email="a@b.co", dob="2004-05-05"))
    assert ok.status_code == 201, ok.text
    eid = ok.json()["enrollment_id"]
    rv = ok.json()["participant_row_version"]
    assert admin.patch(f"/api/participants/{eid}", json={"email": "bad", "row_version": rv}).status_code == 400
    assert admin.patch(f"/api/participants/{eid}", json={"dob": "2999-01-01", "row_version": rv}).status_code == 400


def test_edition_timezone_validated(admin):
    r = admin.post("/api/editions", json={"season_no": 41, "name": "TZ test", "year": 2041, "timezone": "Mars/Phobos"})
    assert r.status_code == 400
    ok = admin.post("/api/editions", json={"season_no": 41, "name": "TZ test", "year": 2041, "timezone": "UTC"})
    assert ok.status_code == 201
    bad = admin.patch(f"/api/editions/{ok.json()['id']}", json={"timezone": "Nope/Nope"})
    assert bad.status_code == 400
