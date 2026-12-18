"""Declarative base and shared column types (TiDB/MySQL first, SQLite for tests)."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, MetaData, Numeric, String
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

BigID = BigInteger().with_variant(Integer(), "sqlite")
DT = DateTime().with_variant(mysql.DATETIME(fsp=3), "mysql")
Dec = Numeric(12, 3)
UUID36 = String(36)


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def new_uuid() -> str:
    return str(uuid.uuid4())


def E(*values: str) -> SAEnum:
    """MySQL/TiDB native ENUM; plain VARCHAR on SQLite. Values are also validated in services."""
    return SAEnum(*values, native_enum=True, create_constraint=False, validate_strings=True, length=24)


def FK(target: str, **kw) -> ForeignKey:
    return ForeignKey(target, ondelete="RESTRICT", **kw)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def pk() -> Mapped[int]:
    return mapped_column(BigID, primary_key=True, autoincrement=True)


def created_cols():
    return (
        mapped_column(DT, default=utcnow, nullable=False),
        mapped_column(BigID, FK("users.id"), nullable=True),
    )


__all__ = ["Base", "BigID", "DT", "Dec", "UUID36", "E", "FK", "utcnow", "new_uuid", "pk", "Decimal"]
