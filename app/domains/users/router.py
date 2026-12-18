"""/api/users: user, role and scope management (users.manage)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.permissions import ROLE_PERMS, ROLES
from app.auth.principal import Principal
from app.auth.router import revoke_user_sessions
from app.core.db import get_db
from app.core.errors import AppError
from app.core.security import hash_password, temp_password, validate_password_strength
from app.models import Category, Edition, Round, TestSession, User, UserRole, UserScope
from app.models.base import utcnow
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, get_or_404, paginate, touch

router = APIRouter(prefix="/users", tags=["users"])
MANAGE = require("users.manage")


class UserIn(BaseModel):
    email: str = Field(min_length=3, max_length=190, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    full_name: str = Field(min_length=2, max_length=120)
    password: str | None = Field(default=None, max_length=200)
    roles: list[str] = []


class UserPatch(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    status: str | None = Field(default=None, pattern="^(ACTIVE|DISABLED)$")
    row_version: int | None = None


class RoleGrant(BaseModel):
    role: str
    edition_id: int | None = None


class RolesIn(BaseModel):
    roles: list[RoleGrant]


class ScopeIn(BaseModel):
    edition_id: int
    round_id: int | None = None
    category_id: int | None = None
    session_id: int | None = None


class ScopesIn(BaseModel):
    scopes: list[ScopeIn]


def user_out(db: Session, u: User) -> dict:
    roles = db.execute(select(UserRole).where(UserRole.user_id == u.id, UserRole.revoked_at.is_(None))).scalars().all()
    scopes = db.execute(select(UserScope).where(UserScope.user_id == u.id)).scalars().all()
    return {
        "id": u.id, "email": u.email, "full_name": u.full_name, "status": u.status,
        "must_change_password": u.must_change_password, "last_login_at": u.last_login_at,
        "locked_until": u.locked_until, "row_version": u.row_version, "created_at": u.created_at,
        "roles": [{"role": r.role_code, "edition_id": r.edition_id} for r in roles],
        "scopes": [{"id": s.id, "edition_id": s.edition_id, "round_id": s.round_id, "category_id": s.category_id,
                    "session_id": s.session_id} for s in scopes],
    }


def _active_super_admins(db: Session) -> int:
    return db.scalar(
        select(func.count(func.distinct(UserRole.user_id))).join(User, User.id == UserRole.user_id).where(
            UserRole.role_code == "SUPER_ADMIN", UserRole.revoked_at.is_(None), User.status == "ACTIVE",
            User.deleted_at.is_(None),
        )
    ) or 0


@router.get("/roles")
def list_roles(p: Principal = Depends(MANAGE)):
    return [{"code": c, "name": n, "permissions": ROLE_PERMS[c]} for c, n, _ in ROLES]


@router.get("")
def list_users(q: str | None = None, page: int = 1, page_size: int = Query(50, le=500),
               p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    stmt = select(User).where(User.deleted_at.is_(None)).order_by(User.full_name)
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(User.email_norm.like(like), func.lower(User.full_name).like(like)))
    res = paginate(db, stmt, page, page_size)
    res["items"] = [user_out(db, u) for u in res["items"]]
    return res


@router.post("", status_code=201)
def create_user(body: UserIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    email_norm = body.email.strip().lower()
    if db.scalar(select(User.id).where(User.email_norm == email_norm)):
        raise AppError("DUPLICATE", "A user with this email already exists")
    pw = body.password or temp_password()
    if err := validate_password_strength(pw):
        raise AppError("VALIDATION_FAILED", err)
    u = User(email=body.email.strip(), email_norm=email_norm, full_name=body.full_name.strip(),
             password_hash=hash_password(pw), must_change_password=True, created_by=p.user_id)
    db.add(u)
    db.flush()
    for code in body.roles:
        if code not in ROLE_PERMS:
            raise AppError("VALIDATION_FAILED", f"Unknown role {code}")
        db.add(UserRole(user_id=u.id, role_code=code, edition_id=None, edition_key=0, granted_by=p.user_id))
    audit(db, p.user_id, "CREATE", "user", u.id, after={**snapshot(u), "roles": body.roles})
    db.commit()
    out = user_out(db, u)
    out["temporary_password"] = pw if not body.password else None
    return out


@router.get("/{user_id}")
def get_user(user_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    return user_out(db, get_or_404(db, User, user_id, "User"))


@router.patch("/{user_id}")
def patch_user(user_id: int, body: UserPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id, "User")
    check_row_version(u, body.row_version)
    before = snapshot(u)
    if body.full_name:
        u.full_name = body.full_name.strip()
    if body.status and body.status != u.status:
        if body.status == "DISABLED":
            if u.id == p.user_id:
                raise AppError("BUSINESS_RULE", "You cannot disable your own account")
            is_sa = db.scalar(select(UserRole.id).where(UserRole.user_id == u.id, UserRole.role_code == "SUPER_ADMIN",
                                                        UserRole.revoked_at.is_(None)))
            if is_sa and _active_super_admins(db) <= 1:
                raise AppError("BUSINESS_RULE", "At least one active Super Admin must remain")
            revoke_user_sessions(db, u.id, "USER_DISABLED")
        u.status = body.status
    touch(u, p.user_id)
    audit(db, p.user_id, "UPDATE", "user", u.id, before=before, after=snapshot(u))
    db.commit()
    return user_out(db, u)


@router.post("/{user_id}/reset-password")
def reset_password(user_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id, "User")
    pw = temp_password()
    u.password_hash = hash_password(pw)
    u.must_change_password = True
    u.failed_logins = 0
    u.locked_until = None
    touch(u, p.user_id)
    revoke_user_sessions(db, u.id, "ADMIN_RESET")
    audit(db, p.user_id, "RESET_PASSWORD", "user", u.id)
    db.commit()
    return {"temporary_password": pw}


@router.put("/{user_id}/roles")
def set_roles(user_id: int, body: RolesIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id, "User")
    wanted = {(g.role, g.edition_id) for g in body.roles}
    for code, ed in wanted:
        if code not in ROLE_PERMS:
            raise AppError("VALIDATION_FAILED", f"Unknown role {code}")
        if ed is not None and db.get(Edition, ed) is None:
            raise AppError("VALIDATION_FAILED", f"Unknown edition {ed}")
    current = db.execute(select(UserRole).where(UserRole.user_id == u.id, UserRole.revoked_at.is_(None))).scalars().all()
    had_sa = any(r.role_code == "SUPER_ADMIN" for r in current)
    will_sa = any(c == "SUPER_ADMIN" for c, _ in wanted)
    if had_sa and not will_sa:
        if u.id == p.user_id:
            raise AppError("BUSINESS_RULE", "You cannot remove your own Super Admin role")
        if _active_super_admins(db) <= 1:
            raise AppError("BUSINESS_RULE", "At least one active Super Admin must remain")
    before = sorted((r.role_code, r.edition_id or 0) for r in current)
    now = utcnow()
    for r in current:
        if (r.role_code, r.edition_id) not in wanted:
            r.revoked_at, r.revoked_by = now, p.user_id
    have = {(r.role_code, r.edition_id) for r in current}
    for code, ed in wanted - have:
        existing = db.scalar(select(UserRole).where(UserRole.user_id == u.id, UserRole.role_code == code,
                                                    UserRole.edition_key == (ed or 0)))
        if existing:  # re-grant a previously revoked row (unique key user/role/edition)
            existing.revoked_at, existing.revoked_by = None, None
            existing.granted_by, existing.granted_at = p.user_id, now
        else:
            db.add(UserRole(user_id=u.id, role_code=code, edition_id=ed, edition_key=ed or 0, granted_by=p.user_id))
    revoke_user_sessions(db, u.id, "ROLES_CHANGED")
    audit(db, p.user_id, "SET_ROLES", "user", u.id, before={"roles": before},
          after={"roles": sorted((c, e or 0) for c, e in wanted)})
    db.commit()
    return user_out(db, u)


@router.put("/{user_id}/scopes")
def set_scopes(user_id: int, body: ScopesIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    u = get_or_404(db, User, user_id, "User")
    for s in body.scopes:
        if db.get(Edition, s.edition_id) is None:
            raise AppError("VALIDATION_FAILED", "Unknown edition")
        if s.round_id:
            r = db.get(Round, s.round_id)
            if r is None or r.edition_id != s.edition_id:
                raise AppError("VALIDATION_FAILED", "Round does not belong to the edition")
        if s.category_id:
            c = db.get(Category, s.category_id)
            if c is None or c.edition_id != s.edition_id:
                raise AppError("VALIDATION_FAILED", "Category does not belong to the edition")
        if s.session_id:
            ts = db.get(TestSession, s.session_id)
            if ts is None or (s.round_id and ts.round_id != s.round_id):
                raise AppError("VALIDATION_FAILED", "Session does not belong to the round")
            if not s.round_id:
                s.round_id = ts.round_id
    old = db.execute(select(UserScope).where(UserScope.user_id == u.id)).scalars().all()
    before = [snapshot(x) for x in old]
    for x in old:
        db.delete(x)
    db.flush()
    for s in body.scopes:
        db.add(UserScope(user_id=u.id, created_by=p.user_id, **s.model_dump()))
    revoke_user_sessions(db, u.id, "SCOPES_CHANGED")
    audit(db, p.user_id, "SET_SCOPES", "user", u.id, before=before, after=[s.model_dump() for s in body.scopes])
    db.commit()
    return user_out(db, u)


@router.delete("/{user_id}/sessions")
def sign_out_everywhere(user_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    get_or_404(db, User, user_id, "User")
    revoke_user_sessions(db, user_id, "ADMIN_SIGN_OUT")
    audit(db, p.user_id, "SIGN_OUT_ALL", "user", user_id)
    db.commit()
    return {"ok": True}
