"""Shared fixtures. Every test gets a fresh SQLite database file and in-memory storage.

TiDB-specific behaviour (row locks, FK/ENUM DDL) is covered by tests/db/test_migration_sql.py (offline DDL) and
the TiDB checks listed in the final report, which need an approved `laksh-test` database.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.update({
    "APP_ENV": "test",
    "APP_BASE_URL": "http://testserver",
    "STORAGE_PROVIDER": "memory",
    "DATABASE_URL": "sqlite://",  # replaced per test
    "LOG_LEVEL": "WARNING",
    "STATIC_DIR": str(Path(__file__).parent / "_no_static"),
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core import ratelimit  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.db import SessionLocal, init_engine  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models import Base, User, UserRole, UserScope  # noqa: E402
from app.services.seed import seed_roles  # noqa: E402
from app.services.storage.memory_storage import MemoryStorage  # noqa: E402
from app.services.storage.storage_factory import set_storage  # noqa: E402

PASSWORD = "Correct-Horse-9"


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'laksh.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    eng = init_engine(get_settings())
    Base.metadata.create_all(eng)
    with SessionLocal() as db:
        seed_roles(db)
        db.commit()
    ratelimit.reset()
    yield
    eng.dispose()


@pytest.fixture
def storage():
    st = MemoryStorage("test-bucket")
    set_storage(st)
    yield st
    set_storage(None)


@pytest.fixture(autouse=True)
def _default_storage(storage):
    return storage


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture
def app():
    from app.main import app as _app

    return _app


def make_user(db, email: str, roles: list = (), scopes: list[dict] = (), password: str = PASSWORD,
              must_change: bool = False, name: str | None = None) -> User:
    u = User(email=email, email_norm=email.lower(), full_name=name or email.split("@")[0].title(),
             password_hash=hash_password(password), must_change_password=must_change)
    db.add(u)
    db.flush()
    for r in roles:
        code, ed = (r, None) if isinstance(r, str) else r
        db.add(UserRole(user_id=u.id, role_code=code, edition_id=ed, edition_key=ed or 0))
    for s in scopes:
        db.add(UserScope(user_id=u.id, **s))
    db.commit()
    return u


class ApiClient(TestClient):
    """TestClient that sends Origin and mirrors the CSRF cookie into X-CSRF-Token (like the SPA)."""

    def request(self, method, url, **kw):
        headers = dict(kw.pop("headers", None) or {})
        headers.setdefault("Origin", "http://testserver")
        csrf = self.csrf()
        if csrf and method.upper() not in ("GET", "HEAD", "OPTIONS"):
            headers.setdefault("X-CSRF-Token", csrf)
        return super().request(method, url, headers=headers, **kw)

    def csrf(self) -> str | None:
        value = None
        for ck in self.cookies.jar:
            if ck.name == "laksh_csrf":
                value = ck.value
        return value

    def replace_cookie(self, name: str, value: str) -> None:
        for ck in list(self.cookies.jar):
            if ck.name == name:
                self.cookies.jar.clear(ck.domain, ck.path, ck.name)
        self.cookies.set(name, value)


def login_client(app, email: str, password: str = PASSWORD) -> ApiClient:
    c = ApiClient(app, base_url="http://testserver")
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def client(app):
    return ApiClient(app, base_url="http://testserver")


@pytest.fixture
def as_user(app, db):
    """as_user('SUPER_ADMIN') or as_user('COACH', scopes=[{...}]) -> logged-in client."""
    counter = {"n": 0}

    def _make(*roles, scopes=(), email=None):
        counter["n"] += 1
        email = email or f"user{counter['n']}_{'_'.join(r if isinstance(r, str) else r[0] for r in roles).lower()}@test.local"
        u = make_user(db, email, roles=list(roles), scopes=list(scopes))
        c = login_client(app, email)
        c.user = u
        return c

    return _make


@pytest.fixture
def admin(as_user):
    return as_user("SUPER_ADMIN")


@pytest.fixture
def world(db):
    from tests.factories import build_world

    return build_world(db)
