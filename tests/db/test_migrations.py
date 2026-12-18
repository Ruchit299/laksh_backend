"""Migration checks that need no TiDB connection.

1. Offline render for MySQL/TiDB: 43 CREATE TABLE statements, every identifier <= 64 chars, no CHECK constraints,
   circular FKs added with ALTER TABLE after both tables exist, quoted `laksh-stage`-safe DDL.
2. Online upgrade -> downgrade on a scratch SQLite file, and the upgraded schema matches the models.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

from app.models import Base

BACKEND = Path(__file__).resolve().parents[2]


def _alembic(args: list[str], env_extra: dict) -> subprocess.CompletedProcess:
    env = {**os.environ, **env_extra}
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=BACKEND, env=env, capture_output=True,
                          text=True, timeout=180)


@pytest.fixture(scope="module")
def mysql_sql() -> str:
    res = _alembic(["upgrade", "head", "--sql"], {"DATABASE_URL": "mysql+pymysql://offline/laksh-stage"})
    assert res.returncode == 0, res.stderr[-2000:]
    return res.stdout


def test_offline_mysql_ddl_has_all_tables(mysql_sql):
    created = [t for t in re.findall(r"CREATE TABLE `?(\w+)`?", mysql_sql) if t != "alembic_version"]
    assert len(created) == 43, sorted(created)
    assert set(created) == set(Base.metadata.tables)


def test_identifiers_fit_mysql_limit(mysql_sql):
    names = re.findall(r"CONSTRAINT `?(\w+)`?", mysql_sql) + re.findall(r"INDEX `?(\w+)`?", mysql_sql)
    assert names
    too_long = [n for n in names if len(n) > 64]
    assert not too_long, too_long


def test_no_check_constraints_relied_on(mysql_sql):
    # TiDB ignores CHECK unless tidb_enable_check_constraint=ON; the design enforces rules in services instead.
    assert "CHECK (" not in mysql_sql.upper().replace("CHECK(", "CHECK (")


def test_circular_fks_added_after_tables(mysql_sql):
    for name in ("fk_result_cells_current_version", "fk_penalty_events_current_revision",
                 "fk_remarks_current_revision", "fk_qualification_decisions_superseded"):
        assert re.search(rf"ALTER TABLE \w+ ADD CONSTRAINT {name} FOREIGN KEY", mysql_sql), name


def test_mysql_types(mysql_sql):
    assert "DATETIME(3)" in mysql_sql
    assert "DECIMAL(12, 3)" in mysql_sql
    assert "ENUM(" in mysql_sql
    assert "ON DELETE RESTRICT" in mysql_sql


def test_upgrade_downgrade_sqlite(tmp_path):
    url = f"sqlite:///{(tmp_path / 'mig.db').as_posix()}"
    res = _alembic(["upgrade", "head"], {"DATABASE_URL": url})
    assert res.returncode == 0, res.stderr[-2000:]
    eng = create_engine(url)
    insp = inspect(eng)
    tables = set(insp.get_table_names()) - {"alembic_version"}
    assert tables == set(Base.metadata.tables)
    for name, table in Base.metadata.tables.items():
        cols = {c["name"] for c in insp.get_columns(name)}
        assert cols == {c.name for c in table.columns}, name
    eng.dispose()
    res = _alembic(["downgrade", "base"], {"DATABASE_URL": url})
    assert res.returncode == 0, res.stderr[-2000:]
    eng = create_engine(url)
    assert set(inspect(eng).get_table_names()) <= {"alembic_version"}
    eng.dispose()


def test_every_model_constraint_and_index_is_in_the_migration(mysql_sql):
    """Regression: the initial revision was missing from the tree. Every named FK / unique / index in the models
    must be rendered by the offline MySQL DDL, otherwise the migration has drifted from the models."""
    from sqlalchemy import ForeignKeyConstraint, UniqueConstraint

    missing = []
    for table in Base.metadata.tables.values():
        for c in table.constraints:
            if isinstance(c, (ForeignKeyConstraint, UniqueConstraint)) and c.name and c.name not in mysql_sql:
                missing.append(c.name)
        for ix in table.indexes:
            if ix.name not in mysql_sql:
                missing.append(ix.name)
    assert not missing, missing
