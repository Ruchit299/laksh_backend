"""/api/participants, /api/enrollments, /api/editions/{id}/id-cards.pdf (blueprint F4, F14, W7).

`{enrollment_id}` is the handle for a participant in an edition (see service module docstring).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.participants import service as svc
from app.domains.participants.schemas import ParticipantIn, ParticipantPatch, ReasonIn
from app.models import Category, College, Edition, Enrollment, Participant
from app.services.common import get_or_404, norm, paginate

router = APIRouter(tags=["participants"])
READ = require("participants.read")
MANAGE = require("participants.manage")


@router.get("/participants")
def list_participants(
    edition_id: int, q: str | None = None, category: int | None = None, college: int | None = None,
    status: str | None = None, page: int = 1, page_size: int = Query(50, le=500),
    p: Principal = Depends(READ), db: Session = Depends(get_db),
):
    stmt = (select(Enrollment, Participant, College, Category)
            .join(Participant, Participant.id == Enrollment.participant_id)
            .join(College, College.id == Enrollment.college_id)
            .join(Category, Category.id == Enrollment.category_id)
            .where(Enrollment.edition_id == edition_id)
            .order_by(Enrollment.registration_no))
    cond = svc.scope_condition(p, "participants.read", edition_id)
    if cond is not None:
        stmt = stmt.where(cond)
    if q:
        n = norm(q)
        stmt = stmt.where(or_(Participant.name_norm.like(f"{n}%"), Participant.name_norm.like(f"% {n}%"),
                              Enrollment.registration_no.like(f"{n}%")))
    if category:
        stmt = stmt.where(Enrollment.category_id == category)
    if college:
        stmt = stmt.where(Enrollment.college_id == college)
    if status:
        stmt = stmt.where(Enrollment.status == status)
    contact = p.allowed("participants.contact", edition_id=edition_id)
    return paginate(db, stmt, page, page_size,
                    mapper=lambda r: svc.enrollment_out(db, r[0], r[1], r[2], r[3], contact=contact))


@router.post("/participants", status_code=201)
def create_participant(body: ParticipantIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    p.check("participants.manage", edition_id=body.edition_id)
    return svc.create_participant(db, p, body)


@router.get("/participants/{enrollment_id}")
def get_participant(enrollment_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    e = svc.load_enrollment(db, enrollment_id)
    svc.check_read(db, p, e)
    return svc.enrollment_out(db, e, contact=p.allowed("participants.contact", edition_id=e.edition_id))


@router.patch("/participants/{enrollment_id}")
def patch_participant(enrollment_id: int, body: ParticipantPatch, p: Principal = Depends(MANAGE),
                      db: Session = Depends(get_db)):
    e = svc.load_enrollment(db, enrollment_id)
    p.check("participants.manage", edition_id=e.edition_id)
    return svc.update_participant(db, p, e, body)


@router.get("/participants/{enrollment_id}/history")
def participant_history(enrollment_id: int, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    e = svc.load_enrollment(db, enrollment_id)
    svc.check_read(db, p, e)
    return svc.history(db, p, e)


@router.get("/enrollments/by-qr/{token}")
def by_qr(token: str, p: Principal = Depends(READ), db: Session = Depends(get_db)):
    e = db.scalar(select(Enrollment).where(Enrollment.qr_token == token.strip()))
    if e is None:
        raise AppError("NOT_FOUND", "No participant for this QR code")
    svc.check_read(db, p, e)
    return svc.enrollment_out(db, e, contact=p.allowed("participants.contact", edition_id=e.edition_id))


def _status(action: str):
    def endpoint(enrollment_id: int, body: ReasonIn, p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
        e = svc.load_enrollment(db, enrollment_id)
        p.check("participants.manage", edition_id=e.edition_id)
        return svc.change_status(db, p, e, action, body.reason)

    endpoint.__name__ = f"enrollment_{action}"
    return endpoint


for _action in ("withdraw", "disqualify", "reinstate"):
    router.add_api_route(f"/enrollments/{{enrollment_id}}/{_action}", _status(_action), methods=["POST"])


@router.get("/editions/{edition_id}/id-cards.pdf")
def id_cards(edition_id: int, category: int | None = None, college: int | None = None,
             p: Principal = Depends(MANAGE), db: Session = Depends(get_db)):
    from app.pdf.id_cards import render_id_cards

    p.check("participants.manage", edition_id=edition_id)
    ed = get_or_404(db, Edition, edition_id, "Edition")
    stmt = (select(Enrollment, Participant, College, Category)
            .join(Participant, Participant.id == Enrollment.participant_id)
            .join(College, College.id == Enrollment.college_id)
            .join(Category, Category.id == Enrollment.category_id)
            .where(Enrollment.edition_id == edition_id).order_by(Category.sort_order, Enrollment.registration_no))
    if category:
        stmt = stmt.where(Enrollment.category_id == category)
    if college:
        stmt = stmt.where(Enrollment.college_id == college)
    rows = db.execute(stmt).all()
    pdf = render_id_cards(ed, [(e, part, col, cat) for e, part, col, cat in rows])
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="id-cards-season-{ed.season_no}.pdf"'})
