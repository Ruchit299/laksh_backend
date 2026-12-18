"""Local end-to-end server: SQLite + in-memory storage + seeded demo data, serving the built PWA.

Used only by Playwright (frontend/playwright.config.ts). Never points at TiDB or Supabase.
  python scripts/e2e_server.py --port 8765
Seeded accounts (password E2e-Password-1): admin@e2e.local (Super Admin), coord@e2e.local (Coordinator),
coach@e2e.local (Coach), operator@e2e.local (Score Entry, scoped to the seeded session), viewer@e2e.local.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    db_path = Path(tempfile.gettempdir()) / f"laksh-e2e-{a.port}.db"
    if db_path.exists():
        db_path.unlink()
    os.environ.update({
        "APP_ENV": "test",
        "APP_BASE_URL": f"http://127.0.0.1:{a.port}",
        "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
        "STORAGE_PROVIDER": "memory",
        "RATE_LIMIT_ENABLED": "false",
        "LOG_LEVEL": "WARNING",
    })
    from app.core.config import get_settings
    from app.core.db import SessionLocal, init_engine
    from app.core.security import hash_password
    from app.models import Base, User, UserRole, UserScope
    from app.services.seed import seed_roles

    get_settings.cache_clear()
    eng = init_engine(get_settings())
    Base.metadata.create_all(eng)
    from tests.factories import build_world

    with SessionLocal() as db:
        seed_roles(db)
        db.commit()
        w = build_world(db, participants=6)
        pw = hash_password("E2e-Password-1")
        accounts = [
            ("admin@e2e.local", "E2E Admin", ["SUPER_ADMIN"], []),
            ("coord@e2e.local", "E2E Coordinator", ["EVENT_COORDINATOR"], []),
            ("coach@e2e.local", "E2E Coach", ["COACH"], [{"edition_id": w.edition.id}]),
            ("operator@e2e.local", "E2E Operator", ["SCORE_ENTRY"],
             [{"edition_id": w.edition.id, "round_id": w.round.id, "session_id": w.session.id}]),
            ("viewer@e2e.local", "E2E Viewer", ["RESULT_VIEWER"], []),
        ]
        for email, name, roles, scopes in accounts:
            u = User(email=email, email_norm=email, full_name=name, password_hash=pw, must_change_password=False)
            db.add(u)
            db.flush()
            for r in roles:
                db.add(UserRole(user_id=u.id, role_code=r, edition_id=None, edition_key=0))
            for s in scopes:
                db.add(UserScope(user_id=u.id, **s))
        db.commit()

    import uvicorn

    from app.main import create_app

    uvicorn.run(create_app(), host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
