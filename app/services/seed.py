"""Reference seeds: roles, and the 4 categories every edition gets."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.permissions import ROLES
from app.models import Category, Edition, Role

CATEGORIES = [
    ("MALE_KSV", "Male - KSV", "M", "KSV", 1),
    ("MALE_NON_KSV", "Male - Non-KSV", "M", "NON_KSV", 2),
    ("FEMALE_KSV", "Female - KSV", "F", "KSV", 3),
    ("FEMALE_NON_KSV", "Female - Non-KSV", "F", "NON_KSV", 4),
]


def seed_roles(db: Session) -> None:
    have = set(db.scalars(select(Role.code)).all())
    for code, name, rank in ROLES:
        if code not in have:
            db.add(Role(code=code, name=name, sort_rank=rank))
    db.flush()


def seed_categories(db: Session, edition: Edition) -> list[Category]:
    have = {c.code for c in db.scalars(select(Category).where(Category.edition_id == edition.id))}
    out = []
    for code, name, g, aff, order in CATEGORIES:
        if code not in have:
            c = Category(edition_id=edition.id, code=code, name=name, gender=g, affiliation=aff, sort_order=order)
            db.add(c)
            out.append(c)
    db.flush()
    return out


def category_for(db: Session, edition_id: int, gender: str, is_ksv: bool) -> Category:
    return db.scalar(select(Category).where(
        Category.edition_id == edition_id, Category.gender == gender,
        Category.affiliation == ("KSV" if is_ksv else "NON_KSV"),
    ))
