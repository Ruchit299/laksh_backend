"""/api/auth: login, logout, me, change-password. Cookies exactly as blueprint section 8."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.auth.deps import check_origin, get_principal, load_principal
from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.core.ratelimit import hit
from app.core.security import (
    hash_password, needs_rehash, new_token, sha256_hex, validate_password_strength, verify_password,
)
from app.models import AuthSession, Category, Edition, User
from app.models.base import utcnow
from app.services.audit import audit

router = APIRouter(prefix="/auth", tags=["auth"])
MAX_FAILURES = 5
LOCK_MINUTES = 15


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=190)
    password: str = Field(min_length=1, max_length=200)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


def set_auth_cookies(response: Response, token: str, csrf: str) -> None:
    s = get_settings()
    max_age = s.SESSION_MAX_DAYS * 86400
    secure = s.is_production
    # __Host- prefix (production): Secure, Path=/, no Domain. SameSite=Strict (same-origin SPA + API).
    response.set_cookie(s.session_cookie, token, max_age=max_age, path="/", secure=secure, httponly=True,
                        samesite="strict")
    response.set_cookie(s.csrf_cookie, csrf, max_age=max_age, path="/", secure=secure, httponly=False,
                        samesite="strict")


def clear_auth_cookies(response: Response) -> None:
    s = get_settings()
    for name, http_only in ((s.session_cookie, True), (s.csrf_cookie, False)):
        response.set_cookie(name, "", max_age=0, path="/", secure=s.is_production, httponly=http_only,
                            samesite="strict")


def create_session(db: Session, user: User, request: Request) -> tuple[AuthSession, str, str]:
    s = get_settings()
    now = utcnow()
    # no free cron: expired rows of this user are deleted at sign-in
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.expires_at < now))
    token, csrf = new_token(), new_token()
    sess = AuthSession(
        user_id=user.id, token_hash=sha256_hex(token), csrf_hash=sha256_hex(csrf), created_at=now,
        expires_at=now + timedelta(days=s.SESSION_MAX_DAYS), idle_expires_at=now + timedelta(hours=s.SESSION_IDLE_HOURS),
        last_seen_at=now, ip=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:255],
    )
    db.add(sess)
    db.flush()
    return sess, token, csrf


def revoke_user_sessions(db: Session, user_id: int, reason: str, except_session: int | None = None) -> None:
    stmt = update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
    if except_session:
        stmt = stmt.where(AuthSession.id != except_session)
    db.execute(stmt.values(revoked_at=utcnow(), revoke_reason=reason))


def me_payload(db: Session, p: Principal) -> dict:
    editions = db.execute(select(Edition).order_by(Edition.season_no.desc())).scalars().all()
    return {
        "user": {"id": p.user_id, "email": p.email, "full_name": p.full_name,
                 "must_change_password": p.must_change_password},
        "roles": [{"role": c, "edition_id": e} for c, e in p.roles],
        "permissions": p.permissions,
        "scopes": [s.__dict__ for s in p.scopes],
        "editions": [{"id": e.id, "name": e.name, "season_no": e.season_no, "status": e.status} for e in editions],
        "categories": [
            {"id": c.id, "edition_id": c.edition_id, "code": c.code, "name": c.name}
            for c in db.execute(select(Category).order_by(Category.edition_id, Category.sort_order)).scalars()
        ],
    }


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    hit("login", request.client.host if request.client else "?", get_settings().LOGIN_RATE)
    now = utcnow()
    user = db.scalar(select(User).where(User.email_norm == body.email.strip().lower()))
    if user is None or user.deleted_at is not None:
        verify_password(body.password, hash_password("timing-equaliser"))
        raise AppError("INVALID_CREDENTIALS", "Email or password is incorrect")
    if user.locked_until and user.locked_until > now:
        raise AppError("ACCOUNT_LOCKED", "Too many failed attempts. Try again later.",
                       {"locked_until": user.locked_until.isoformat()})
    if not verify_password(body.password, user.password_hash):
        user.failed_logins += 1
        if user.failed_logins >= MAX_FAILURES:
            user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            user.failed_logins = 0
            audit(db, user.id, "LOCKOUT", "user", user.id)
        db.commit()
        raise AppError("INVALID_CREDENTIALS", "Email or password is incorrect")
    if user.status != "ACTIVE":
        raise AppError("INVALID_CREDENTIALS", "Email or password is incorrect")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    sess, token, csrf = create_session(db, user, request)
    audit(db, user.id, "LOGIN", "user", user.id)
    db.commit()
    set_auth_cookies(response, token, csrf)
    return me_payload(db, load_principal(db, sess, user))


@router.post("/logout")
def logout(response: Response, p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    sess = db.get(AuthSession, p.session_id)
    if sess:
        sess.revoked_at = utcnow()
        sess.revoke_reason = "LOGOUT"
    audit(db, p.user_id, "LOGOUT", "user", p.user_id)
    db.commit()
    clear_auth_cookies(response)
    return {"ok": True}


@router.get("/me")
def me(p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    return me_payload(db, p)


@router.post("/change-password")
def change_password(body: ChangePasswordIn, request: Request, response: Response,
                    p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    user = db.get(User, p.user_id)
    if not verify_password(body.current_password, user.password_hash):
        raise AppError("INVALID_CREDENTIALS", "Current password is incorrect")
    if err := validate_password_strength(body.new_password):
        raise AppError("VALIDATION_FAILED", err)
    if body.new_password == body.current_password:
        raise AppError("VALIDATION_FAILED", "New password must differ from the current one")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    user.row_version += 1
    revoke_user_sessions(db, user.id, "PASSWORD_CHANGED")
    sess, token, csrf = create_session(db, user, request)  # rotate session + CSRF
    audit(db, user.id, "PASSWORD_CHANGE", "user", user.id)
    db.commit()
    set_auth_cookies(response, token, csrf)
    return me_payload(db, load_principal(db, sess, user))
