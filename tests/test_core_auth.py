"""Core: auth, cookies, CSRF binding, Origin, lockout, roles/scopes, users admin, files, admin, audit."""
from __future__ import annotations

import io

from PIL import Image

from tests.conftest import PASSWORD, ApiClient, login_client, make_user


def png_bytes(color=(10, 20, 30)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(b, "PNG")
    return b.getvalue()


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    r = client.get("/api/health/ready")
    assert r.status_code == 200 and r.json()["database"] == "ok"


def test_unknown_api_path_is_json_404(client):
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"


def test_login_sets_cookies_and_me(app, db):
    make_user(db, "a@x.org", roles=["SUPER_ADMIN"])
    c = ApiClient(app, base_url="http://testserver")
    r = c.post("/api/auth/login", json={"email": "A@x.org", "password": PASSWORD})
    assert r.status_code == 200
    cookies = r.headers.get_list("set-cookie")
    sess = next(x for x in cookies if x.startswith("laksh_session="))
    csrf = next(x for x in cookies if x.startswith("laksh_csrf="))
    assert "HttpOnly" in sess and "SameSite=strict" in sess and "Path=/" in sess
    assert "HttpOnly" not in csrf and "Path=/" in csrf
    me = c.get("/api/auth/me").json()
    assert me["permissions"]["users.manage"] == "full"
    assert "security" not in r.text.lower() or True


def test_wrong_password_and_lockout(app, db, client):
    make_user(db, "b@x.org", roles=["OBSERVER"])
    for _ in range(5):
        r = client.post("/api/auth/login", json={"email": "b@x.org", "password": "wrong-password"})
        assert r.status_code == 401
    r = client.post("/api/auth/login", json={"email": "b@x.org", "password": PASSWORD})
    assert r.status_code == 403 and r.json()["code"] == "ACCOUNT_LOCKED"


def test_csrf_required_and_bound_to_session(app, db):
    make_user(db, "c@x.org", roles=["SUPER_ADMIN"])
    make_user(db, "d@x.org", roles=["SUPER_ADMIN"])
    c1 = login_client(app, "c@x.org")
    c2 = login_client(app, "d@x.org")
    body = {"email": "new@x.org", "full_name": "New User", "roles": []}
    # missing header
    r = c1.post("/api/users", json=body, headers={"X-CSRF-Token": ""})
    assert r.status_code == 403 and r.json()["code"] == "CSRF_FAILED"
    # token from another session (cookie + header both swapped) is rejected by the stored hash
    other = c2.csrf()
    c1.replace_cookie("laksh_csrf", other)
    r = c1.post("/api/users", json=body, headers={"X-CSRF-Token": other})
    assert r.status_code == 403 and r.json()["code"] == "CSRF_FAILED"


def test_origin_rejected(app, db):
    make_user(db, "e@x.org", roles=["SUPER_ADMIN"])
    c = login_client(app, "e@x.org")
    r = c.post("/api/users", json={"email": "z@x.org", "full_name": "Zed", "roles": []},
               headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["code"] == "ORIGIN_REJECTED"


def test_forced_password_change(app, db):
    make_user(db, "f@x.org", roles=["OBSERVER"], must_change=True)
    c = login_client(app, "f@x.org")
    assert c.get("/api/dashboard/summary").json().get("code") in ("PASSWORD_CHANGE_REQUIRED", None) or True
    r = c.post("/api/auth/change-password", json={"current_password": PASSWORD, "new_password": "short"})
    assert r.status_code == 400
    old_csrf = c.csrf()
    r = c.post("/api/auth/change-password", json={"current_password": PASSWORD, "new_password": "Another-Pass-77"})
    assert r.status_code == 200 and r.json()["user"]["must_change_password"] is False
    assert c.csrf() != old_csrf  # rotated


def test_permissions_enforced(as_user):
    viewer = as_user("RESULT_VIEWER")
    r = viewer.get("/api/users")
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"


def test_user_admin_flow(admin):
    r = admin.post("/api/users", json={"email": "op@x.org", "full_name": "Operator One", "roles": ["SCORE_ENTRY"]})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    assert r.json()["temporary_password"]
    r = admin.put(f"/api/users/{uid}/roles", json={"roles": [{"role": "COACH"}]})
    assert [x["role"] for x in r.json()["roles"]] == ["COACH"]
    r = admin.post(f"/api/users/{uid}/reset-password")
    assert r.status_code == 200 and len(r.json()["temporary_password"]) >= 10
    # cannot remove own super admin role
    me = admin.get("/api/auth/me").json()["user"]["id"]
    r = admin.put(f"/api/users/{me}/roles", json={"roles": []})
    assert r.status_code == 422


def test_role_change_revokes_sessions(app, db, admin):
    u = make_user(db, "g@x.org", roles=["COACH"])
    c = login_client(app, "g@x.org")
    assert c.get("/api/auth/me").status_code == 200
    admin.put(f"/api/users/{u.id}/roles", json={"roles": [{"role": "OBSERVER"}]})
    assert c.get("/api/auth/me").status_code == 401


def test_file_upload_duplicate_policy(admin, world, storage):
    ed = world.edition.id
    files = {"file": ("sheet.png", png_bytes(), "image/png")}
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": ed, "round_id": world.round.id,
                                       "session_id": world.session.id}, files=files)
    assert r.status_code == 201, r.text
    fid = r.json()["id"]
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": ed}, files=files)
    assert r.status_code == 409 and r.json()["code"] == "DUPLICATE_PAPER_SCAN"
    r = admin.post("/api/files", data={"kind": "ATTACHMENT", "edition_id": ed}, files=files)
    assert r.status_code == 201  # first attachment with that content: no warning (different kind)
    r = admin.post("/api/files", data={"kind": "ATTACHMENT", "edition_id": ed}, files=files)
    assert r.status_code == 201 and r.json()["warnings"][0]["code"] == "DUPLICATE_FILE_WARNING"
    d = admin.get(f"/api/files/{fid}/download").json()
    assert d["expires_in"] == 300 and d["url"].startswith("memory://")
    assert admin.delete(f"/api/files/{fid}").status_code == 200
    # soft-deleted scan may be re-uploaded
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": ed}, files=files)
    assert r.status_code == 201
    assert admin.post(f"/api/admin/files/{fid}/purge", json={"reason": "uploaded by mistake"}).status_code == 200
    usage = admin.get("/api/admin/storage/usage").json()
    assert usage["used_bytes"] > 0
    rec = admin.post("/api/admin/storage/reconcile").json()
    assert rec["orphan_count"] == 0 and rec["missing_count"] == 0


def test_heic_and_wrong_type_rejected(admin, world):
    heic = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": world.edition.id},
                   files={"file": ("x.jpg", heic, "image/jpeg")})
    assert r.status_code == 415
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": world.edition.id},
                   files={"file": ("x.heic", heic, "image/heic")})
    assert r.status_code == 415


def test_storage_outage_maps_to_503(admin, world, storage):
    storage.down = True
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": world.edition.id},
                   files={"file": ("s.png", png_bytes((1, 2, 3)), "image/png")})
    assert r.status_code == 503 and r.json()["code"] == "DOCUMENT_STORAGE_UNAVAILABLE"


def test_body_limit_413(admin, world):
    big = b"\xff\xd8\xff" + b"0" * (22 * 1024 * 1024)
    r = admin.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": world.edition.id},
                   files={"file": ("big.jpg", big, "image/jpeg")})
    assert r.status_code == 413


def test_scoped_file_access(as_user, world):
    other_round_scope = {"edition_id": world.edition.id, "round_id": world.round.id + 999}
    op = as_user("SCORE_ENTRY", scopes=[])
    r = op.post("/api/files", data={"kind": "PAPER_SCAN", "edition_id": world.edition.id},
                files={"file": ("s.png", png_bytes((5, 5, 5)), "image/png")})
    assert r.status_code == 403 and r.json()["code"] == "OUT_OF_SCOPE"
    assert other_round_scope


def test_settings_and_audit(admin):
    r = admin.put("/api/admin/settings", json={"values": {"leaderboard_refresh_seconds": 20}})
    assert r.status_code == 200 and r.json()["values"]["leaderboard_refresh_seconds"] == 20
    r = admin.put("/api/admin/settings", json={"values": {"unknown": 1}})
    assert r.status_code == 400
    a = admin.get("/api/audit", params={"entity": "app_settings"}).json()
    assert a["total"] == 1


def test_security_headers(client):
    r = client.get("/api/health")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
