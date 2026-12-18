"""College lookup + recategorisation (blueprint F3)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.principal import Principal
from app.core.errors import AppError
from app.models import College, CollegeAlias, Enrollment, Participant, Round, University
from app.services.audit import audit
from app.services.common import bump_data, norm, touch
from app.services.seed import category_for


def resolve_college(db: Session, text: str | None) -> College | None:
    """Exact normalised college name first, then alias. Soft-deleted colleges never match."""
    n = norm(text)
    if not n:
        return None
    c = db.scalar(select(College).where(College.name_norm == n, College.deleted_at.is_(None)).order_by(College.id))
    if c:
        return c
    a = db.scalar(select(CollegeAlias).where(CollegeAlias.alias_norm == n))
    if a:
        c = db.get(College, a.college_id)
        if c and c.deleted_at is None:
            return c
    return None


def recategorise(db: Session, p: Principal, college: College, reason: str) -> dict:
    """Move this college's enrollments to the category derived from gender + university.is_ksv.

    Non-locked rounds of affected editions get bump_data (invalidating approvals). Locked rounds are not changed;
    they are reported so a Super Admin can reopen them.
    """
    uni = db.get(University, college.university_id)
    moved, editions = [], set()
    for e, part in db.execute(select(Enrollment, Participant).join(Participant, Participant.id == Enrollment.participant_id)
                              .where(Enrollment.college_id == college.id)).all():
        cat = category_for(db, e.edition_id, part.gender, uni.is_ksv)
        if cat is None:
            raise AppError("CONFIG_INCOMPLETE", "Edition is missing a category for this gender/affiliation")
        if cat.id != e.category_id:
            moved.append({"enrollment_id": e.id, "from": e.category_id, "to": cat.id})
            e.category_id = cat.id
            touch(e, p.user_id)
            editions.add(e.edition_id)
    locked = []
    for ed in editions:
        for r in db.scalars(select(Round).where(Round.edition_id == ed).with_for_update()):
            if r.status == "LOCKED":
                locked.append(r.id)
            else:
                bump_data(db, r, p.user_id, f"recategorise college {college.id}")
    audit(db, p.user_id, "RECATEGORISE", "college", college.id, after={"moved": moved, "locked_rounds": locked},
          reason=reason)
    db.commit()
    return {"moved": len(moved), "changes": moved, "locked_rounds_not_changed": locked}
