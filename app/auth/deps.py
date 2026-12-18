"""FastAPI dependencies: session cookie -> Principal, CSRF + Origin checks, permission guard."""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.principal import Principal, ScopeRow
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.core.ratelimit import hit
from app.core.security import consteq, sha256_hex
from app.models import AuthSession, User, UserRole, UserScope
from app.models.base import utcnow

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
PASSWORD_EXEMPT = ("/api/auth/",)


def _origin_of(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}".lower()


def check_origin(request: Request) -> None:
    """Writes must come from the app's own origin (Origin header, else Sec-Fetch-Site)."""
    expected = _origin_of(get_settings().APP_BASE_URL)
    origin = request.headers.get("origin")
    if origin:
        if origin.lower().rstrip("/") != expected:
            raise AppError("ORIGIN_REJECTED", "Request origin not allowed")
        return
    if request.headers.get("sec-fetch-site") == "same-origin":
        return
    raise AppError("ORIGIN_REJECTED", "Missing Origin header")


def load_principal(db: Session, sess: AuthSession, user: User) -> Principal:
    roles = db.execute(
        select(UserRole.role_code, UserRole.edition_id).where(UserRole.user_id == user.id, UserRole.revoked_at.is_(None))
    ).all()
    scopes = db.execute(
        select(UserScope.edition_id, UserScope.round_id, UserScope.category_id, UserScope.session_id).where(
            UserScope.user_id == user.id
        )
    ).all()
    return Principal(
        user_id=user.id, email=user.email, full_name=user.full_name, session_id=sess.id,
        must_change_password=user.must_change_password,
        roles=[(r[0], r[1]) for r in roles], scopes=[ScopeRow(*s) for s in scopes],
    )


def get_principal(request: Request, db: Session = Depends(get_db)) -> Principal:
    s = get_settings()
    token = request.cookies.get(s.session_cookie)
    if not token:
        raise AppError("NOT_AUTHENTICATED", "Please sign in")
    sess = db.scalar(select(AuthSession).where(AuthSession.token_hash == sha256_hex(token)))
    now = utcnow()
    if sess is None or sess.revoked_at is not None:
        raise AppError("NOT_AUTHENTICATED", "Please sign in")
    if sess.expires_at <= now or sess.idle_expires_at <= now:
        raise AppError("SESSION_EXPIRED", "Session expired, please sign in again")
    user = db.get(User, sess.user_id)
    if user is None or user.status != "ACTIVE" or user.deleted_at is not None:
        raise AppError("NOT_AUTHENTICATED", "Account disabled")

    if request.method not in SAFE_METHODS:
        check_origin(request)
        header = request.headers.get("x-csrf-token")
        cookie = request.cookies.get(s.csrf_cookie)
        if not (consteq(header, cookie) and consteq(sha256_hex(header or ""), sess.csrf_hash)):
            raise AppError("CSRF_FAILED", "Security token missing or invalid, reload the page")
        hit("write", str(user.id), s.WRITE_RATE)

    # sliding idle expiry, written at most once a minute
    if (now - sess.last_seen_at) > timedelta(minutes=1):
        sess.last_seen_at = now
        sess.idle_expires_at = min(now + timedelta(hours=s.SESSION_IDLE_HOURS), sess.expires_at)
        db.commit()

    p = load_principal(db, sess, user)
    if p.must_change_password and not request.url.path.startswith(PASSWORD_EXEMPT):
        raise AppError("PASSWORD_CHANGE_REQUIRED", "You must change your password first")
    request.state.principal = p
    return p


def require(perm: str):
    """Coarse permission guard (full or scoped). Services do the fine scope check."""

    def _dep(p: Principal = Depends(get_principal)) -> Principal:
        if not p.has(perm):
            raise AppError("FORBIDDEN", f"Missing permission {perm}")
        return p

    return _dep


def require_any(*perms: str):
    def _dep(p: Principal = Depends(get_principal)) -> Principal:
        if not any(p.has(x) for x in perms):
            raise AppError("FORBIDDEN", f"Missing permission {' or '.join(perms)}")
        return p

    return _dep
