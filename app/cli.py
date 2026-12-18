"""Operator CLI (run on a developer machine, never automatically on Render).

  python -m app.cli seed-roles
  python -m app.cli create-admin --email you@example.org --name "Full Name"
  python -m app.cli check-db          # read-only: version, txn mode, FK + CHECK settings, table count

The admin password is read interactively (or from LAKSH_ADMIN_PASSWORD) and never printed.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from sqlalchemy import select, text

from app.core.db import SessionLocal, get_engine
from app.core.security import hash_password, validate_password_strength
from app.models import User, UserRole
from app.services.seed import seed_roles


def cmd_seed_roles(_):
    with SessionLocal() as db:
        seed_roles(db)
        db.commit()
    print("roles seeded")


def cmd_create_admin(a):
    pw = os.environ.get("LAKSH_ADMIN_PASSWORD") or getpass.getpass("Password (min 10 chars): ")
    if err := validate_password_strength(pw):
        sys.exit(err)
    with SessionLocal() as db:
        seed_roles(db)
        email_norm = a.email.strip().lower()
        if db.scalar(select(User.id).where(User.email_norm == email_norm)):
            sys.exit("user already exists")
        u = User(email=a.email.strip(), email_norm=email_norm, full_name=a.name.strip(),
                 password_hash=hash_password(pw), must_change_password=not a.no_force_change)
        db.add(u)
        db.flush()
        db.add(UserRole(user_id=u.id, role_code="SUPER_ADMIN", edition_id=None, edition_key=0))
        db.commit()
        print(f"super admin created id={u.id}")


def cmd_check_db(_):
    eng = get_engine()
    with eng.connect() as c:
        if eng.dialect.name != "mysql":
            print("dialect", eng.dialect.name)
            return
        print("version", c.execute(text("SELECT VERSION()")).scalar())
        for var in ("tidb_txn_mode", "tidb_enable_foreign_key", "tidb_enable_check_constraint", "transaction_isolation"):
            row = c.execute(text("SHOW VARIABLES LIKE :v"), {"v": var}).first()
            print(var, row[1] if row else "(n/a)")
        print("tables", c.execute(text("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()")).scalar())


def main():
    ap = argparse.ArgumentParser(prog="app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed-roles").set_defaults(fn=cmd_seed_roles)
    ca = sub.add_parser("create-admin")
    ca.add_argument("--email", required=True)
    ca.add_argument("--name", required=True)
    ca.add_argument("--no-force-change", action="store_true")
    ca.set_defaults(fn=cmd_create_admin)
    sub.add_parser("check-db").set_defaults(fn=cmd_check_db)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
