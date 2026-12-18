"""Test data builder: one edition, 4 categories, KSV + non-KSV colleges, a Battery Test round configured like the
2023 sample sheets (60 Mt, Shuttle Run 6x10, V Drill ranked by SUM of seconds; Situp/Pushup/SBJ/Coordination
recorded only), a venue, a session and participants assigned to it.

No penalty values are configured here: tests that need penalties create their own rules explicitly.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import (
    College, Edition, Enrollment, GradeScale, Participant, Round, RoundCategoryConfig, RoundParticipant,
    ScoringProfile, SessionEntry, Task, TestSession, University, Venue,
)
from app.services.common import norm
from app.services.seed import category_for, seed_categories


@dataclass
class World:
    edition: Edition
    categories: dict
    ksv_college: College
    other_college: College
    venue: Venue
    round: Round
    tasks: dict
    session: TestSession
    enrollments: list = field(default_factory=list)


def add_participant(db: Session, w: World, name: str, gender: str = "M", ksv: bool = True, session: bool = True,
                    reg: str | None = None) -> Enrollment:
    p = Participant(full_name=name, name_norm=norm(name), gender=gender)
    db.add(p)
    db.flush()
    cat = category_for(db, w.edition.id, gender, ksv)
    n = len(w.enrollments) + 1
    e = Enrollment(edition_id=w.edition.id, participant_id=p.id, college_id=(w.ksv_college if ksv else w.other_college).id,
                   category_id=cat.id, registration_no=reg or f"L6-{n:04d}", qr_token=secrets.token_urlsafe(16)[:22],
                   status="ACTIVE")
    db.add(e)
    db.flush()
    db.add(RoundParticipant(round_id=w.round.id, enrollment_id=e.id, status="ELIGIBLE", source="SEED"))
    if session:
        db.add(SessionEntry(session_id=w.session.id, enrollment_id=e.id, sr_no=n))
    db.flush()
    w.enrollments.append(e)
    return e


def build_world(db: Session, participants: int = 6) -> World:
    ed = Edition(season_no=6, name="Laksh Season-6", year=2026, status="ACTIVE", reg_prefix="L6")
    db.add(ed)
    db.flush()
    seed_categories(db, ed)
    ksv = University(name="Kadi Sarva Vishwavidyalaya", name_norm=norm("Kadi Sarva Vishwavidyalaya"), short_code="KSV",
                     is_ksv=True)
    other = University(name="Gujarat University", name_norm=norm("Gujarat University"), is_ksv=False)
    db.add_all([ksv, other])
    db.flush()
    c1 = College(university_id=ksv.id, name="LDRP Institute", name_norm=norm("LDRP Institute"))
    c2 = College(university_id=other.id, name="City Arts College", name_norm=norm("City Arts College"))
    venue = Venue(name="Gandhinagar", name_norm=norm("Gandhinagar"))
    db.add_all([c1, c2, venue])
    db.flush()
    r = Round(edition_id=ed.id, seq=1, code="BT", name="Battery Test", kind="BATTERY", status="OPEN", rule_version=1)
    db.add(r)
    db.flush()
    specs = [
        ("M60", "60 Mt", "TIME", "SECONDS", "LOWER", True),
        ("SR", "Shuttle Run 6x10", "TIME", "SECONDS", "LOWER", True),
        ("VD", "V Drill", "TIME", "SECONDS", "LOWER", True),
        ("SITUP", "Situp", "COUNT", "REPS", "HIGHER", False),
        ("PUSHUP", "Pushup", "COUNT", "REPS", "HIGHER", False),
        ("SBJ", "Standing Broad Jump", "DISTANCE", "METRES", "HIGHER", False),
        ("COORD", "Coordination Test", "GRADE", "GRADE", "HIGHER", False),
    ]
    tasks = {}
    for i, (code, name, measure, unit, better, ranked) in enumerate(specs):
        t = Task(round_id=r.id, code=code, name=name, measure=measure, unit=unit, better=better, max_attempts=1,
                 attempt_policy="BEST", decimals=2, counts_toward_rank=ranked, sort_order=i,
                 min_valid=Decimal("0") if measure != "GRADE" else None,
                 max_valid=Decimal("600") if measure == "TIME" else None)
        db.add(t)
        tasks[code] = t
    db.flush()
    for g, o in (("E", 1), ("G", 2), ("S", 3)):  # ordinal only; S/G/E meaning is decision D9
        db.add(GradeScale(task_id=tasks["COORD"].id, grade=g, ordinal=o))
    db.add(ScoringProfile(round_id=r.id, version=1, result_unit="SECONDS", result_better="LOWER", aggregate="SUM",
                          ranking_task_ids=[tasks[c].id for c in ("M60", "SR", "VD")], incomplete_policy="HOLD"))
    cats = {c.code: c for c in db.query(__import__("app.models", fromlist=["Category"]).Category)
            .filter_by(edition_id=ed.id)}
    for c in cats.values():
        db.add(RoundCategoryConfig(round_id=r.id, category_id=c.id))
    s = TestSession(round_id=r.id, venue_id=venue.id, session_date=date(2026, 12, 1), slot_label="Slot 1",
                    status="IN_PROGRESS")
    db.add(s)
    db.flush()
    w = World(ed, cats, c1, c2, venue, r, tasks, s)
    names = ["Aarav Patel", "Vivaan Shah", "Diya Mehta", "Isha Desai", "Kabir Joshi", "Anaya Rao"]
    for i in range(participants):
        add_participant(db, w, names[i % len(names)] + ("" if i < len(names) else f" {i}"),
                        gender="M" if i % 2 == 0 else "F", ksv=i < 4)
    db.commit()
    return w
