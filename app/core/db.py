"""SQLAlchemy engine, session factory and transaction helpers.

TiDB notes (verified against TiDB v8.5 behaviour, see blueprint section 4):
* TLS with certificate + hostname verification (certifi CA bundle).
* `SELECT ... FOR UPDATE` only; `FOR SHARE` is a no-op on TiDB by default.
* CHECK constraints are NOT enforced by TiDB by default -> rules are enforced in services.
* Pool recycles before TiDB's 340 s idle timeout.
"""
from __future__ import annotations

from collections.abc import Iterator

import certifi
from sqlalchemy import URL, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings

_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def build_url(s: Settings) -> URL | str:
    if s.DATABASE_URL:
        return s.DATABASE_URL
    return URL.create(
        "mysql+pymysql",
        username=s.DB_USERNAME,
        password=s.DB_PASSWORD.get_secret_value(),
        host=s.DB_HOST,
        port=s.DB_PORT,
        database=s.DB_DATABASE,
        query={"charset": "utf8mb4"},
    )


def make_engine(s: Settings) -> Engine:
    url = build_url(s)
    if isinstance(url, str) and url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, future=True)

        @event.listens_for(eng, "connect")
        def _fk_on(dbapi_conn, _):  # sqlite needs FK enforcement switched on per connection
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        return eng
    return create_engine(
        url,
        pool_size=s.DB_POOL_SIZE,
        max_overflow=s.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
        pool_recycle=s.DB_POOL_RECYCLE,
        connect_args={
            "ssl": {"ca": certifi.where()},
            "ssl_verify_cert": True,
            "ssl_verify_identity": True,
            "connect_timeout": 15,
            "read_timeout": 60,
            "write_timeout": 60,
        },
        future=True,
    )


def init_engine(s: Settings | None = None) -> Engine:
    global _engine, _SessionLocal
    s = s or get_settings()
    _engine = make_engine(s)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False, future=True)
    return _engine


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    return _engine  # type: ignore[return-value]


def SessionLocal() -> Session:
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal()  # type: ignore[misc]


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
