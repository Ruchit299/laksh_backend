"""/api/editions, /api/editions/{id}/categories, /api/venues (blueprint F2)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.deps import get_principal, require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.editions.schemas import CategoriesIn, EditionIn, EditionPatch, VenueIn, VenuePatch
from app.models import Category, Edition, Enrollment, Venue
from app.models.base import utcnow
from app.services.audit import audit, snapshot
from app.services.common import check_row_version, clean_name, edition_writable, get_or_404, norm, touch
from app.services.seed import seed_categories

router = APIRouter(tags=["editions"])
MANAGE = require("edition.manage")


def edition_out(db: Session, e: Edition) -> dict:
    n = db.scalar(select(func.count()).select_from(Enrollment).where(Enrollment.edition_id == e.id)) or 0
    return {
        "id": e.id, "season_no": e.season_no, "name": e.name, "year": e.year, "status": e.status,
        "starts_on": e.starts_on, "ends_on": e.ends_on, "timezone": e.timezone, "reg_prefix": e.reg_prefix,
        "row_version": e.row_version, "created_at": e.created_at, "enrollment_count": n,
    }


def category_out(c: Category) -> dict:
    return {"id": c.id, "edition_id": c.edition_id, "code": c.code, "name": c.name, "gender": c.gender,
            "affiliation": c.affiliation, "sort_order": c.sort_order}


def venue_out(v: Venue) -> dict:
    return {"id": v.id, "name": v.name, "address": v.address, "row_version": v.row_version,
            "deleted_at": v.deleted_at}


# ------------------------------------------------------------------------------- editions
@router.get("/editions")
def list_editions(p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    eds = db.scalars(select(Edition).order_by(Edition.season_no.desc())).all()
    return {"items": [edition_out(db, e) for e in eds], "total": len(eds), "page": 1, "page_size": len(eds)}


@router.post("/editions", status_code=201)
def create_edition(body: EditionIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    if db.scalar(select(Edition.id).where(Edition.season_no == body.season_no)):
        raise AppError("DUPLICATE", f"Season {body.season_no} already exists")
    if body.starts_on and body.ends_on and body.ends_on < body.starts_on:
        raise AppError("VALIDATION_FAILED", "End date is before start date")
    e = Edition(**body.model_dump(), status="DRAFT", created_by=p.user_id)
    e.name = clean_name(e.name)
    e.reg_prefix = e.reg_prefix.upper()
    db.add(e)
    db.flush()
    seed_categories(db, e)
    audit(db, p.user_id, "CREATE", "edition", e.id, after=snapshot(e), edition_id=e.id)
    db.commit()
    return edition_out(db, e)


@router.get("/editions/{edition_id}")
def get_edition(edition_id: int, p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    return edition_out(db, get_or_404(db, Edition, edition_id, "Edition"))


@router.patch("/editions/{edition_id}")
def patch_edition(edition_id: int, body: EditionPatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    e = edition_writable(db, edition_id)
    check_row_version(e, body.row_version)
    before = snapshot(e)
    data = body.model_dump(exclude_unset=True, exclude={"row_version"})
    for k, v in data.items():
        if v is None and k in ("name", "year", "timezone", "reg_prefix"):
            continue
        setattr(e, k, v)
    if e.reg_prefix:
        e.reg_prefix = e.reg_prefix.upper()
    if e.starts_on and e.ends_on and e.ends_on < e.starts_on:
        raise AppError("VALIDATION_FAILED", "End date is before start date")
    touch(e, p.user_id)
    audit(db, p.user_id, "UPDATE", "edition", e.id, before=before, after=snapshot(e), edition_id=e.id)
    db.commit()
    return edition_out(db, e)


def _transition(db: Session, p: Principal, edition_id: int, allowed: tuple[str, ...], target: str) -> dict:
    e = get_or_404(db, Edition, edition_id, "Edition")
    if e.status not in allowed:
        raise AppError("INVALID_STATE", f"Edition is {e.status}; cannot move to {target}")
    if target == "ACTIVE":
        other = db.scalar(select(Edition).where(Edition.status == "ACTIVE", Edition.id != e.id))
        if other:
            raise AppError("INVALID_STATE", f"{other.name} is already active; complete it first")
    before = e.status
    e.status = target
    touch(e, p.user_id)
    audit(db, p.user_id, target, "edition", e.id, before={"status": before}, after={"status": target},
          edition_id=e.id)
    db.commit()
    return edition_out(db, e)


@router.post("/editions/{edition_id}/activate")
def activate(edition_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    return _transition(db, p, edition_id, ("DRAFT", "COMPLETED"), "ACTIVE")


@router.post("/editions/{edition_id}/complete")
def complete(edition_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    return _transition(db, p, edition_id, ("ACTIVE",), "COMPLETED")


@router.post("/editions/{edition_id}/archive")
def archive(edition_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    return _transition(db, p, edition_id, ("DRAFT", "COMPLETED"), "ARCHIVED")


# ----------------------------------------------------------------------------- categories
@router.get("/editions/{edition_id}/categories")
def list_categories(edition_id: int, p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    get_or_404(db, Edition, edition_id, "Edition")
    cats = db.scalars(select(Category).where(Category.edition_id == edition_id).order_by(Category.sort_order)).all()
    return [category_out(c) for c in cats]


@router.put("/editions/{edition_id}/categories")
def put_categories(edition_id: int, body: CategoriesIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    edition_writable(db, edition_id)
    has_enrollments = bool(db.scalar(select(func.count()).select_from(Enrollment).where(
        Enrollment.edition_id == edition_id)))
    cats = {c.id: c for c in db.scalars(select(Category).where(Category.edition_id == edition_id))}
    before = [category_out(c) for c in cats.values()]
    for item in body.categories:
        c = cats.get(item.id)
        if c is None:
            raise AppError("VALIDATION_FAILED", f"Category {item.id} is not in this edition")
        if (item.gender and item.gender != c.gender) or (item.affiliation and item.affiliation != c.affiliation):
            if has_enrollments:
                raise AppError("BUSINESS_RULE", "Category gender/affiliation is frozen once participants exist")
            c.gender = item.gender or c.gender
            c.affiliation = item.affiliation or c.affiliation
        if item.name:
            c.name = clean_name(item.name)
        if item.sort_order is not None:
            c.sort_order = item.sort_order
    pairs = [(c.gender, c.affiliation) for c in cats.values()]
    if len(set(pairs)) != len(pairs):
        raise AppError("VALIDATION_FAILED", "Each category needs a unique gender + affiliation")
    audit(db, p.user_id, "UPDATE", "categories", edition_id, before=before,
          after=[category_out(c) for c in cats.values()], edition_id=edition_id)
    db.commit()
    return [category_out(c) for c in sorted(cats.values(), key=lambda c: c.sort_order)]


# --------------------------------------------------------------------------------- venues
@router.get("/venues")
def list_venues(include_deleted: bool = False, p: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    stmt = select(Venue).order_by(Venue.name)
    if not include_deleted:
        stmt = stmt.where(Venue.deleted_at.is_(None))
    vs = db.scalars(stmt).all()
    return {"items": [venue_out(v) for v in vs], "total": len(vs), "page": 1, "page_size": len(vs)}


@router.post("/venues", status_code=201)
def create_venue(body: VenueIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    nn = norm(body.name)
    existing = db.scalar(select(Venue).where(Venue.name_norm == nn))
    if existing and existing.deleted_at is None:
        raise AppError("DUPLICATE", "A venue with this name exists")
    if existing:  # restore soft-deleted venue (unique name_norm)
        existing.deleted_at, existing.deleted_by = None, None
        existing.address = body.address
        touch(existing, p.user_id)
        v = existing
    else:
        v = Venue(name=clean_name(body.name), name_norm=nn, address=body.address, created_by=p.user_id)
        db.add(v)
    db.flush()
    audit(db, p.user_id, "CREATE", "venue", v.id, after=snapshot(v))
    db.commit()
    return venue_out(v)


@router.patch("/venues/{venue_id}")
def patch_venue(venue_id: int, body: VenuePatch, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    v = get_or_404(db, Venue, venue_id, "Venue")
    check_row_version(v, body.row_version)
    before = snapshot(v)
    if body.name:
        nn = norm(body.name)
        if db.scalar(select(Venue.id).where(Venue.name_norm == nn, Venue.id != v.id)):
            raise AppError("DUPLICATE", "A venue with this name exists")
        v.name, v.name_norm = clean_name(body.name), nn
    if body.address is not None:
        v.address = body.address
    touch(v, p.user_id)
    audit(db, p.user_id, "UPDATE", "venue", v.id, before=before, after=snapshot(v))
    db.commit()
    return venue_out(v)


@router.delete("/venues/{venue_id}")
def delete_venue(venue_id: int, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    v = get_or_404(db, Venue, venue_id, "Venue")
    v.deleted_at, v.deleted_by = utcnow(), p.user_id
    audit(db, p.user_id, "SOFT_DELETE", "venue", v.id)
    db.commit()
    return venue_out(v)
