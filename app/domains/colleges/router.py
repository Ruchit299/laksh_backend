"""/api/universities, /api/colleges, /api/college-aliases (blueprint F3)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from app.core.schemas import TrimmedModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.deps import get_principal, require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.colleges.service import recategorise
from app.models import College, CollegeAlias, Enrollment, University
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, clean_name, get_or_404, norm, paginate, touch

router = APIRouter(tags=["colleges"])
MANAGE = require("masterdata.manage")


class UniversityIn(TrimmedModel):
    name: str = Field(min_length=2, max_length=190)
    short_code: str | None = Field(default=None, max_length=32)
    is_ksv: bool = False


class UniversityPatch(TrimmedModel):
    name: str | None = Field(default=None, min_length=2, max_length=190)
    short_code: str | None = Field(default=None, max_length=32)
    is_ksv: bool | None = None
    row_version: int | None = None


class CollegeIn(TrimmedModel):
    university_id: int
    name: str = Field(min_length=2, max_length=190)
    short_code: str | None = Field(default=None, max_length=32)


class CollegePatch(TrimmedModel):
    university_id: int | None = None
    name: str | None = Field(default=None, min_length=2, max_length=190)
    short_code: str | None = Field(default=None, max_length=32)
    row_version: int | None = None


class AliasIn(TrimmedModel):
    alias: str = Field(min_length=1, max_length=190)


class ReasonIn(TrimmedModel):
    reason: str = Field(min_length=3, max_length=500)


def uni_out(u: University) -> dict:
    return {"id": u.id, "name": u.name, "short_code": u.short_code, "is_ksv": u.is_ksv, "row_version": u.row_version}


def college_out(db: Session, c: College, uni: University | None = None) -> dict:
    uni = uni or db.get(University, c.university_id)
    aliases = db.scalars(select(CollegeAlias).where(CollegeAlias.college_id == c.id).order_by(CollegeAlias.alias)).all()
    return {"id": c.id, "university_id": c.university_id, "university_name": uni.name if uni else None,
            "is_ksv": bool(uni and uni.is_ksv), "name": c.name, "short_code": c.short_code,
            "row_version": c.row_version, "aliases": [{"id": a.id, "alias": a.alias} for a in aliases]}


def _alias_taken(db: Session, n: str) -> bool:
    return bool(db.scalar(select(CollegeAlias.id).where(CollegeAlias.alias_norm == n)))


# ----------------------------------------------------------------------------- universities
@router.get("/universities")
def list_universities(p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    us = db.scalars(select(University).where(University.deleted_at.is_(None)).order_by(University.name)).all()
    return {"items": [uni_out(u) for u in us], "total": len(us), "page": 1, "page_size": len(us)}


@router.post("/universities", status_code=201)
def create_university(body: UniversityIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    n = norm(body.name)
    if db.scalar(select(University.id).where(University.name_norm == n)):
        raise AppError("DUPLICATE", "University already exists")
    u = University(name=clean_name(body.name), name_norm=n, short_code=body.short_code, is_ksv=body.is_ksv,
                   created_by=p.user_id)
    db.add(u)
    db.flush()
    audit(db, p.user_id, "CREATE", "university", u.id, after=snapshot(u))
    db.commit()
    return uni_out(u)


@router.patch("/universities/{uni_id}")
def patch_university(uni_id: int, body: UniversityPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    u = get_or_404(db, University, uni_id, "University")
    check_row_version(u, body.row_version)
    before = snapshot(u)
    if body.name:
        n = norm(body.name)
        if db.scalar(select(University.id).where(University.name_norm == n, University.id != u.id)):
            raise AppError("DUPLICATE", "University already exists")
        u.name, u.name_norm = clean_name(body.name), n
    if body.short_code is not None:
        u.short_code = body.short_code
    warning = None
    if body.is_ksv is not None and body.is_ksv != u.is_ksv:
        u.is_ksv = body.is_ksv
        warning = ("Existing participants were not moved. Use 'recategorise' on each college to move them.")
    touch(u, p.user_id)
    audit(db, p.user_id, "UPDATE", "university", u.id, before=before, after=snapshot(u))
    db.commit()
    return {**uni_out(u), "warning": warning}


# ---------------------------------------------------------------------------------- colleges
@router.get("/colleges")
def list_colleges(q: str | None = None, university_id: int | None = None, page: int = 1,
                  page_size: int = Query(100, le=500), p: Principal = Depends(get_principal),
                  db: Session = Depends(get_db)):
    stmt = (select(College, University).join(University, University.id == College.university_id)
            .where(College.deleted_at.is_(None)).order_by(College.name))
    if university_id:
        stmt = stmt.where(College.university_id == university_id)
    if q:
        n = f"%{norm(q)}%"
        stmt = stmt.where(or_(College.name_norm.like(n), College.id.in_(
            select(CollegeAlias.college_id).where(CollegeAlias.alias_norm.like(n)))))
    return paginate(db, stmt, page, page_size, mapper=lambda r: college_out(db, r[0], r[1]))


@router.post("/colleges", status_code=201)
def create_college(body: CollegeIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    get_or_404(db, University, body.university_id, "University")
    n = norm(body.name)
    if db.scalar(select(College.id).where(College.university_id == body.university_id, College.name_norm == n)):
        raise AppError("DUPLICATE", "College already exists in this university")
    c = College(university_id=body.university_id, name=clean_name(body.name), name_norm=n,
                short_code=body.short_code, created_by=p.user_id)
    db.add(c)
    db.flush()
    audit(db, p.user_id, "CREATE", "college", c.id, after=snapshot(c))
    db.commit()
    return college_out(db, c)


@router.patch("/colleges/{college_id}")
def patch_college(college_id: int, body: CollegePatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    c = get_or_404(db, College, college_id, "College")
    check_row_version(c, body.row_version)
    before = snapshot(c)
    warning = None
    if body.university_id and body.university_id != c.university_id:
        get_or_404(db, University, body.university_id, "University")
        c.university_id = body.university_id
        if db.scalar(select(func.count()).select_from(Enrollment).where(Enrollment.college_id == c.id)):
            warning = "Participants were not moved. Use 'recategorise' to move them to the new category."
    if body.name:
        n = norm(body.name)
        if db.scalar(select(College.id).where(College.university_id == c.university_id, College.name_norm == n,
                                              College.id != c.id)):
            raise AppError("DUPLICATE", "College already exists in this university")
        c.name, c.name_norm = clean_name(body.name), n
    if body.short_code is not None:
        c.short_code = body.short_code
    touch(c, p.user_id)
    audit(db, p.user_id, "UPDATE", "college", c.id, before=before, after=snapshot(c))
    db.commit()
    return {**college_out(db, c), "warning": warning}


@router.post("/colleges/{college_id}/aliases", status_code=201)
def add_alias(college_id: int, body: AliasIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    c = get_or_404(db, College, college_id, "College")
    n = norm(body.alias)
    if _alias_taken(db, n):
        raise AppError("DUPLICATE", "This alias is already used")
    a = CollegeAlias(college_id=c.id, alias=clean_name(body.alias), alias_norm=n, created_by=p.user_id)
    db.add(a)
    db.flush()
    audit(db, p.user_id, "CREATE", "college_alias", a.id, after=snapshot(a))
    db.commit()
    return college_out(db, c)


@router.delete("/college-aliases/{alias_id}")
def delete_alias(alias_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    a = db.get(CollegeAlias, alias_id)
    if a is None:
        raise AppError("NOT_FOUND", "Alias not found")
    before = snapshot(a)
    db.delete(a)
    audit(db, p.user_id, "DELETE", "college_alias", alias_id, before=before)
    db.commit()
    return {"ok": True}


@router.post("/colleges/{college_id}/recategorise")
def recategorise_college(college_id: int, body: ReasonIn, p: Principal = Depends(MANAGE),
                         db: Session = Depends(get_db)):
    if not p.has("rounds.reopen"):
        raise AppError("FORBIDDEN", "Recategorising needs masterdata.manage and rounds.reopen")
    return recategorise(db, p, get_or_404(db, College, college_id, "College"), body.reason)
