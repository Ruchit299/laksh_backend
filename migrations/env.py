"""Alembic environment.

Online mode connects with the same verified-TLS engine as the app (app.core.db.make_engine), so run it only
with the dedicated migration user and ONLY after the operator approved the exact SQL (see `--sql` offline mode).

Offline mode (`alembic upgrade head --sql`) renders MySQL/TiDB DDL without connecting.
"""
from __future__ import annotations

import sys
from pathlib import Path

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.core.db import build_url, make_engine  # noqa: E402
from app.models import Base  # noqa: E402

config = context.config
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    s = get_settings()
    url = context.get_x_argument(as_dictionary=True).get("url") or (
        s.DATABASE_URL or "mysql+pymysql://offline-render/laksh-stage"
    )
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=False,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    s = get_settings()
    engine = make_engine(s)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
    _ = build_url  # keep import for type checkers


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
