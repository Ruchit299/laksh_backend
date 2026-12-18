"""All 43 tables of the Laksh schema (blueprint Revision 2, section 5).

Conventions
* BIGINT auto-increment ids (UUID CHAR(36) for files.id and sync_operations.op_id).
* DATETIME(3) UTC. DECIMAL(12,3) with an explicit unit column for measured values.
* Every *_by / actor column is a FK to users.id. Every FK is ON DELETE RESTRICT.
* History tables (task_result_versions, penalty_event_revisions, remark_revisions, audit_log,
  sync_operations, round_approvals, scoring_profiles, penalty_rules) are insert-only.
* Rules that would be CHECK constraints are enforced in services (TiDB ignores CHECK by default).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, Date, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from app.models.base import DT, FK, UUID36, Base, BigID, Dec, E, new_uuid, utcnow


# --------------------------------------------------------------------------------------- mixins
class Created:
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)

    @declared_attr
    def created_by(cls) -> Mapped[int | None]:
        return mapped_column(BigID, FK("users.id"), nullable=True)


class Audited(Created):
    updated_at: Mapped[datetime | None] = mapped_column(DT, onupdate=utcnow, nullable=True)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    @declared_attr
    def updated_by(cls) -> Mapped[int | None]:
        return mapped_column(BigID, FK("users.id"), nullable=True)


class SoftDelete:
    deleted_at: Mapped[datetime | None] = mapped_column(DT, nullable=True)

    @declared_attr
    def deleted_by(cls) -> Mapped[int | None]:
        return mapped_column(BigID, FK("users.id"), nullable=True)


# ============================================================================ A. identity (5)
class User(Audited, SoftDelete, Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(190), nullable=False)
    email_norm: Mapped[str] = mapped_column(String(190), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(E("ACTIVE", "DISABLED"), default="ACTIVE", nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DT)
    last_login_at: Mapped[datetime | None] = mapped_column(DT)


class Role(Base):
    __tablename__ = "roles"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_rank: Mapped[int] = mapped_column(Integer, nullable=False)


class UserRole(Base):
    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_code", "edition_key"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    role_code: Mapped[str] = mapped_column(String(32), FK("roles.code"), nullable=False)
    edition_id: Mapped[int | None] = mapped_column(BigID, FK("editions.id"))
    edition_key: Mapped[int] = mapped_column(BigID, nullable=False, default=0)  # COALESCE(edition_id,0)
    granted_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    granted_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DT)
    revoked_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))


class UserScope(Created, Base):
    __tablename__ = "user_scopes"
    __table_args__ = (Index(None, "user_id", "edition_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    round_id: Mapped[int | None] = mapped_column(BigID, FK("rounds.id"))
    category_id: Mapped[int | None] = mapped_column(BigID, FK("categories.id"))
    session_id: Mapped[int | None] = mapped_column(BigID, FK("test_sessions.id"))


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (Index(None, "user_id", "revoked_at"), Index(None, "expires_at"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    csrf_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DT, nullable=False)
    idle_expires_at: Mapped[datetime] = mapped_column(DT, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    revoked_at: Mapped[datetime | None] = mapped_column(DT)
    revoke_reason: Mapped[str | None] = mapped_column(String(64))


# ========================================================================== B. reference (7)
class Edition(Audited, Base):
    __tablename__ = "editions"
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    season_no: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(E("DRAFT", "ACTIVE", "COMPLETED", "ARCHIVED"), default="DRAFT", nullable=False)
    starts_on: Mapped[date | None] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata", nullable=False)
    reg_prefix: Mapped[str] = mapped_column(String(8), default="L6", nullable=False)


class University(Audited, SoftDelete, Base):
    __tablename__ = "universities"
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(190), nullable=False)
    name_norm: Mapped[str] = mapped_column(String(190), nullable=False, unique=True)
    short_code: Mapped[str | None] = mapped_column(String(32))
    is_ksv: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class College(Audited, SoftDelete, Base):
    __tablename__ = "colleges"
    __table_args__ = (UniqueConstraint("university_id", "name_norm"), Index(None, "name_norm"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    university_id: Mapped[int] = mapped_column(BigID, FK("universities.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(190), nullable=False)
    name_norm: Mapped[str] = mapped_column(String(190), nullable=False)
    short_code: Mapped[str | None] = mapped_column(String(32))


class CollegeAlias(Created, Base):
    __tablename__ = "college_aliases"
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    college_id: Mapped[int] = mapped_column(BigID, FK("colleges.id"), nullable=False)
    alias: Mapped[str] = mapped_column(String(190), nullable=False)
    alias_norm: Mapped[str] = mapped_column(String(190), nullable=False, unique=True)


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("edition_id", "code"), UniqueConstraint("edition_id", "gender", "affiliation"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    gender: Mapped[str] = mapped_column(E("M", "F"), nullable=False)
    affiliation: Mapped[str] = mapped_column(E("KSV", "NON_KSV"), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Venue(Audited, SoftDelete, Base):
    __tablename__ = "venues"
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_norm: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    address: Mapped[str | None] = mapped_column(String(255))


class AppSetting(Base):
    __tablename__ = "app_settings"
    setting_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    updated_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow, onupdate=utcnow, nullable=False)


# ======================================================================= C. participants (2)
class Participant(Audited, SoftDelete, Base):
    __tablename__ = "participants"
    __table_args__ = (Index(None, "name_norm"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_norm: Mapped[str] = mapped_column(String(120), nullable=False)
    gender: Mapped[str] = mapped_column(E("M", "F"), nullable=False)
    dob: Mapped[date | None] = mapped_column(Date)
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(190))


class Enrollment(Audited, Base):
    __tablename__ = "enrollments"
    __table_args__ = (
        UniqueConstraint("edition_id", "registration_no"),
        UniqueConstraint("edition_id", "participant_id"),
        Index(None, "edition_id", "category_id"),
        Index(None, "college_id"),
    )
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    participant_id: Mapped[int] = mapped_column(BigID, FK("participants.id"), nullable=False)
    college_id: Mapped[int] = mapped_column(BigID, FK("colleges.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigID, FK("categories.id"), nullable=False)
    registration_no: Mapped[str] = mapped_column(String(32), nullable=False)
    qr_token: Mapped[str] = mapped_column(String(22), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(
        E("REGISTERED", "ACTIVE", "WITHDRAWN", "DISQUALIFIED"), default="REGISTERED", nullable=False
    )
    status_reason: Mapped[str | None] = mapped_column(String(500))


# ===================================================================== D. event structure (9)
class Round(Audited, Base):
    __tablename__ = "rounds"
    __table_args__ = (UniqueConstraint("edition_id", "seq"), UniqueConstraint("edition_id", "code"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(E("BATTERY", "ELIMINATION", "FINAL", "CUSTOM"), nullable=False)
    status: Mapped[str] = mapped_column(
        E("DRAFT", "OPEN", "ENTRY_CLOSED", "UNDER_REVIEW", "APPROVED", "LOCKED"), default="DRAFT", nullable=False
    )
    rule_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    data_generation: Mapped[int] = mapped_column(BigID, default=0, nullable=False)
    calc_generation: Mapped[int] = mapped_column(BigID, default=-1, nullable=False)
    calc_rule_version: Mapped[int] = mapped_column(Integer, default=-1, nullable=False)
    locked_at: Mapped[datetime | None] = mapped_column(DT)
    locked_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))


class RoundCategoryConfig(Audited, Base):
    __tablename__ = "round_category_config"
    __table_args__ = (UniqueConstraint("round_id", "category_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigID, FK("categories.id"), nullable=False)
    qualify_count: Mapped[int | None] = mapped_column(Integer)
    cutoff_tie_policy: Mapped[str | None] = mapped_column(E("MANUAL", "INCLUDE_ALL", "STRICT_N"))


class Task(Audited, Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("round_id", "code"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    measure: Mapped[str] = mapped_column(E("TIME", "COUNT", "DISTANCE", "GRADE", "POINTS"), nullable=False)
    unit: Mapped[str] = mapped_column(E("SECONDS", "REPS", "METRES", "GRADE", "POINTS"), nullable=False)
    better: Mapped[str] = mapped_column(E("LOWER", "HIGHER"), nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    attempt_policy: Mapped[str] = mapped_column(E("BEST", "LAST", "AVERAGE"), default="BEST", nullable=False)
    min_valid: Mapped[Decimal | None] = mapped_column(Dec)
    max_valid: Mapped[Decimal | None] = mapped_column(Dec)
    decimals: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    counts_toward_rank: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class TaskCategoryRule(Base):
    __tablename__ = "task_category_rules"
    __table_args__ = (UniqueConstraint("task_id", "category_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(BigID, FK("tasks.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigID, FK("categories.id"), nullable=False)
    min_valid: Mapped[Decimal | None] = mapped_column(Dec)
    max_valid: Mapped[Decimal | None] = mapped_column(Dec)
    min_standard: Mapped[Decimal | None] = mapped_column(Dec)
    max_standard: Mapped[Decimal | None] = mapped_column(Dec)


class GradeScale(Base):
    __tablename__ = "grade_scales"
    __table_args__ = (UniqueConstraint("task_id", "grade"), UniqueConstraint("task_id", "ordinal"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(BigID, FK("tasks.id"), nullable=False)
    grade: Mapped[str] = mapped_column(String(8), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    points: Mapped[Decimal | None] = mapped_column(Dec)


class ScoringProfile(Base):
    __tablename__ = "scoring_profiles"
    __table_args__ = (UniqueConstraint("round_id", "version"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    result_unit: Mapped[str] = mapped_column(E("SECONDS", "POINTS"), nullable=False)
    result_better: Mapped[str] = mapped_column(E("LOWER", "HIGHER"), nullable=False)
    aggregate: Mapped[str] = mapped_column(E("SUM", "WEIGHTED_POINTS", "EXPRESSION"), nullable=False)
    expression: Mapped[str | None] = mapped_column(Text)
    conversions: Mapped[Any] = mapped_column(JSON, nullable=True)
    ranking_task_ids: Mapped[Any] = mapped_column(JSON, nullable=False)
    tiebreak: Mapped[Any] = mapped_column(JSON, nullable=True)
    incomplete_policy: Mapped[str] = mapped_column(E("HOLD", "EXCLUDE", "FIXED_VALUE"), default="HOLD", nullable=False)
    fixed_value: Mapped[Decimal | None] = mapped_column(Dec)
    percent_base: Mapped[str | None] = mapped_column(E("RAW", "AFTER_ABSOLUTE"))
    percent_combine: Mapped[str | None] = mapped_column(E("ADDITIVE", "COMPOUND"))
    points_floor_zero: Mapped[bool | None] = mapped_column(Boolean)
    rounding: Mapped[Any] = mapped_column(JSON, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class TestSession(Audited, Base):
    __tablename__ = "test_sessions"
    __table_args__ = (UniqueConstraint("round_id", "venue_id", "session_date", "slot_label"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    venue_id: Mapped[int] = mapped_column(BigID, FK("venues.id"), nullable=False)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    slot_label: Mapped[str] = mapped_column(String(32), nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DT)
    status: Mapped[str] = mapped_column(E("PLANNED", "IN_PROGRESS", "DONE"), default="PLANNED", nullable=False)


class SessionEntry(Created, Base):
    __tablename__ = "session_entries"
    __table_args__ = (
        UniqueConstraint("session_id", "enrollment_id"),
        UniqueConstraint("session_id", "sr_no"),
        Index(None, "enrollment_id"),
    )
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(BigID, FK("test_sessions.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    sr_no: Mapped[int] = mapped_column(Integer, nullable=False)


class RoundParticipant(Audited, Base):
    __tablename__ = "round_participants"
    __table_args__ = (
        UniqueConstraint("round_id", "enrollment_id"),
        Index(None, "round_id", "status"),
        Index(None, "enrollment_id"),
    )
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        E("ELIGIBLE", "QUALIFIED", "ELIMINATED", "HELD", "WITHDRAWN", "DISQUALIFIED"), default="ELIGIBLE", nullable=False
    )
    source: Mapped[str] = mapped_column(E("SEED", "PROMOTION", "OVERRIDE"), default="SEED", nullable=False)
    source_round_id: Mapped[int | None] = mapped_column(BigID, FK("rounds.id"))


# ============================================================ E. results / penalties / remarks (9)
class ResultCell(Base):
    __tablename__ = "result_cells"
    __table_args__ = (
        UniqueConstraint("task_id", "enrollment_id", "attempt_no"),
        Index(None, "round_id", "enrollment_id"),
        Index(None, "session_id"),
    )
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    task_id: Mapped[int] = mapped_column(BigID, FK("tasks.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    session_id: Mapped[int | None] = mapped_column(BigID, FK("test_sessions.id"))
    current_version_id: Mapped[int | None] = mapped_column(
        BigID, FK("task_result_versions.id", use_alter=True, name="fk_result_cells_current_version")
    )
    current_version_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_status: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    created_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))


class TaskResultVersion(Base):
    __tablename__ = "task_result_versions"
    __table_args__ = (UniqueConstraint("cell_id", "version_no"), Index(None, "import_batch_id"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    cell_id: Mapped[int] = mapped_column(BigID, FK("result_cells.id"), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    value_num: Mapped[Decimal | None] = mapped_column(Dec)
    value_grade: Mapped[str | None] = mapped_column(String(8))
    unit: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(E("OK", "FOUL", "DNS", "DNF", "DQ", "CLEARED"), nullable=False)
    change_kind: Mapped[str] = mapped_column(E("ENTRY", "CORRECTION", "IMPORT", "IMPORT_REVERT"), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(E("GRID", "CARD", "OFFLINE", "EXCEL"), nullable=False)
    import_batch_id: Mapped[int | None] = mapped_column(BigID, FK("import_batches.id"))
    sync_op_id: Mapped[str | None] = mapped_column(UUID36, FK("sync_operations.op_id"))
    actor_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class PenaltyType(Audited, Base):
    __tablename__ = "penalty_types"
    __table_args__ = (UniqueConstraint("edition_id", "code"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    effect: Mapped[str] = mapped_column(E("ADD_TIME", "SUBTRACT_POINTS", "PERCENT_REDUCTION", "DISQUALIFY"), nullable=False)
    value_unit: Mapped[str] = mapped_column(E("SECONDS", "POINTS", "PERCENT", "NONE"), nullable=False)


class PenaltyRule(Base):
    __tablename__ = "penalty_rules"
    __table_args__ = (UniqueConstraint("round_id", "rule_version", "penalty_type_id", "task_key"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    penalty_type_id: Mapped[int] = mapped_column(BigID, FK("penalty_types.id"), nullable=False)
    target: Mapped[str] = mapped_column(E("TASK", "ROUND_TOTAL"), nullable=False)
    task_id: Mapped[int | None] = mapped_column(BigID, FK("tasks.id"))
    task_key: Mapped[int] = mapped_column(BigID, nullable=False, default=0)
    value: Mapped[Decimal | None] = mapped_column(Dec)
    max_count: Mapped[int | None] = mapped_column(Integer)
    dq_scope: Mapped[str | None] = mapped_column(E("TASK", "ROUND"))
    created_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class PenaltyAlias(Created, Base):
    __tablename__ = "penalty_aliases"
    __table_args__ = (UniqueConstraint("edition_id", "alias_norm"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    penalty_type_id: Mapped[int] = mapped_column(BigID, FK("penalty_types.id"), nullable=False)
    alias: Mapped[str] = mapped_column(String(120), nullable=False)
    alias_norm: Mapped[str] = mapped_column(String(120), nullable=False)
    task_hint_id: Mapped[int | None] = mapped_column(BigID, FK("tasks.id"))


class PenaltyEvent(Base):
    __tablename__ = "penalty_events"
    __table_args__ = (Index(None, "round_id", "current_status"), Index(None, "round_id", "enrollment_id"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    task_id: Mapped[int | None] = mapped_column(BigID, FK("tasks.id"))
    current_revision_id: Mapped[int | None] = mapped_column(
        BigID, FK("penalty_event_revisions.id", use_alter=True, name="fk_penalty_events_current_revision")
    )
    current_revision_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_status: Mapped[str] = mapped_column(String(16), default="PROPOSED", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    created_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))


class PenaltyEventRevision(Base):
    __tablename__ = "penalty_event_revisions"
    __table_args__ = (UniqueConstraint("penalty_event_id", "revision_no"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    penalty_event_id: Mapped[int] = mapped_column(BigID, FK("penalty_events.id"), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(
        E("PROPOSE", "EDIT", "CONFIRM", "REJECT", "OVERRIDE", "WITHDRAW", "REOPEN"), nullable=False
    )
    penalty_type_id: Mapped[int] = mapped_column(BigID, FK("penalty_types.id"), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    value_override: Mapped[Decimal | None] = mapped_column(Dec)
    status_after: Mapped[str] = mapped_column(E("PROPOSED", "CONFIRMED", "REJECTED", "WITHDRAWN"), nullable=False)
    source: Mapped[str] = mapped_column(E("ENTRY", "EXCEL_PARSED", "COACH"), nullable=False)
    source_text: Mapped[str | None] = mapped_column(String(500))
    reason: Mapped[str | None] = mapped_column(String(500))
    import_batch_id: Mapped[int | None] = mapped_column(BigID, FK("import_batches.id"))
    sync_op_id: Mapped[str | None] = mapped_column(UUID36, FK("sync_operations.op_id"))
    actor_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class Remark(Base):
    __tablename__ = "remarks"
    __table_args__ = (Index(None, "round_id", "enrollment_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    task_id: Mapped[int | None] = mapped_column(BigID, FK("tasks.id"))
    current_revision_id: Mapped[int | None] = mapped_column(
        BigID, FK("remark_revisions.id", use_alter=True, name="fk_remarks_current_revision")
    )
    current_revision_no: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_status: Mapped[str] = mapped_column(String(16), default="ACTIVE", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    created_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))


class RemarkRevision(Base):
    __tablename__ = "remark_revisions"
    __table_args__ = (UniqueConstraint("remark_id", "revision_no"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    remark_id: Mapped[int] = mapped_column(BigID, FK("remarks.id"), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(E("ADD", "EDIT", "WITHDRAW"), nullable=False)
    kind: Mapped[str] = mapped_column(
        E("GENERAL", "TECHNICAL", "RULE_VIOLATION", "PERFORMANCE", "DQ_FLAG"), nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status_after: Mapped[str] = mapped_column(E("ACTIVE", "WITHDRAWN"), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500))
    sync_op_id: Mapped[str | None] = mapped_column(UUID36, FK("sync_operations.op_id"))
    actor_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


# ================================================================ F. derived + decisions (5)
class CalcTaskResult(Base):
    __tablename__ = "calc_task_results"
    __table_args__ = (UniqueConstraint("round_id", "enrollment_id", "task_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    task_id: Mapped[int] = mapped_column(BigID, FK("tasks.id"), nullable=False)
    chosen_version_id: Mapped[int | None] = mapped_column(BigID, FK("task_result_versions.id"))
    raw_value: Mapped[Decimal | None] = mapped_column(Dec)
    raw_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    time_penalty_seconds: Mapped[Decimal | None] = mapped_column(Dec)
    points_deduction: Mapped[Decimal | None] = mapped_column(Dec)
    percent_reduction: Mapped[Decimal | None] = mapped_column(Dec)
    adjusted_value: Mapped[Decimal | None] = mapped_column(Dec)
    points_value: Mapped[Decimal | None] = mapped_column(Dec)
    outcome: Mapped[str] = mapped_column(E("OK", "INCOMPLETE", "DQ"), nullable=False)
    calc_generation: Mapped[int] = mapped_column(BigID, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)


class CalcResult(Base):
    __tablename__ = "calc_results"
    __table_args__ = (UniqueConstraint("round_id", "enrollment_id"), Index(None, "round_id", "category_id", "outcome"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigID, FK("categories.id"), nullable=False)
    result_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    result_better: Mapped[str] = mapped_column(String(8), nullable=False)
    raw_total: Mapped[Decimal | None] = mapped_column(Dec)
    time_penalty_seconds: Mapped[Decimal | None] = mapped_column(Dec)
    points_deduction: Mapped[Decimal | None] = mapped_column(Dec)
    percent_reduction: Mapped[Decimal | None] = mapped_column(Dec)
    final_value: Mapped[Decimal | None] = mapped_column(Dec)
    outcome: Mapped[str] = mapped_column(E("RANKED", "INCOMPLETE", "DISQUALIFIED", "NOT_ELIGIBLE"), nullable=False)
    flags: Mapped[Any] = mapped_column(JSON, nullable=True)
    calc_generation: Mapped[int] = mapped_column(BigID, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class Ranking(Base):
    __tablename__ = "rankings"
    __table_args__ = (UniqueConstraint("round_id", "enrollment_id"), Index(None, "round_id", "category_id", "rank_no"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigID, FK("categories.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    rank_no: Mapped[int] = mapped_column(Integer, nullable=False)
    tie_group: Mapped[int | None] = mapped_column(Integer)
    tiebreak_trace: Mapped[Any] = mapped_column(JSON, nullable=True)
    provisional: Mapped[str] = mapped_column(E("IN", "OUT", "TIE_AT_CUT"), nullable=False)
    calc_generation: Mapped[int] = mapped_column(BigID, nullable=False)


class RoundApproval(Base):
    __tablename__ = "round_approvals"
    __table_args__ = (Index(None, "round_id", "created_at"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    category_id: Mapped[int | None] = mapped_column(BigID, FK("categories.id"))
    action: Mapped[str] = mapped_column(
        E("SUBMITTED", "APPROVED", "REJECTED", "LOCKED", "REOPENED", "INVALIDATED"), nullable=False
    )
    actor_id: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    reason: Mapped[str | None] = mapped_column(String(500))
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    calc_generation: Mapped[int] = mapped_column(BigID, nullable=False)
    snapshot: Mapped[Any] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class QualificationDecision(Base):
    __tablename__ = "qualification_decisions"
    __table_args__ = (Index(None, "round_id", "enrollment_id"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    enrollment_id: Mapped[int] = mapped_column(BigID, FK("enrollments.id"), nullable=False)
    decision: Mapped[str] = mapped_column(E("QUALIFIED", "ELIMINATED", "HELD"), nullable=False)
    basis: Mapped[str] = mapped_column(
        E("CUTOFF", "TIE_RESOLUTION", "OVERRIDE", "DISQUALIFIED", "WITHDRAWN"), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(String(500))
    approval_id: Mapped[int | None] = mapped_column(BigID, FK("round_approvals.id"))
    decided_by: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    superseded_by: Mapped[int | None] = mapped_column(
        BigID, FK("qualification_decisions.id", use_alter=True, name="fk_qualification_decisions_superseded")
    )


# ====================================================================== G. files + imports (4)
class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("bucket_name", "storage_key"),
        UniqueConstraint("edition_id", "scan_dup_key"),
        Index(None, "edition_id", "kind", "sha256"),
        Index(None, "session_id", "kind"),
    )
    id: Mapped[str] = mapped_column(UUID36, primary_key=True, default=new_uuid)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    round_id: Mapped[int | None] = mapped_column(BigID, FK("rounds.id"))
    session_id: Mapped[int | None] = mapped_column(BigID, FK("test_sessions.id"))
    storage_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    bucket_name: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_name: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(BigID, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(E("EXCEL", "PAPER_SCAN", "ATTACHMENT"), nullable=False)
    uploaded_by: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DT)
    deleted_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    purged_at: Mapped[datetime | None] = mapped_column(DT)
    purged_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    scan_dup_key: Mapped[str | None] = mapped_column(String(64))  # = sha256 only for ACTIVE paper scans


class ImportMappingProfile(Created, Base):
    __tablename__ = "import_mapping_profiles"
    __table_args__ = (UniqueConstraint("edition_id", "name"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(E("PARTICIPANTS", "RESULTS", "COLLEGES"), nullable=False)
    mapping: Mapped[Any] = mapped_column(JSON, nullable=False)


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (Index(None, "edition_id", "created_at"), Index(None, "file_id"))
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int] = mapped_column(BigID, FK("editions.id"), nullable=False)
    round_id: Mapped[int | None] = mapped_column(BigID, FK("rounds.id"))
    session_id: Mapped[int | None] = mapped_column(BigID, FK("test_sessions.id"))
    kind: Mapped[str] = mapped_column(E("PARTICIPANTS", "RESULTS", "COLLEGES"), nullable=False)
    file_id: Mapped[str] = mapped_column(UUID36, FK("files.id"), nullable=False)
    template_version: Mapped[str | None] = mapped_column(String(32))
    mapping_profile_id: Mapped[int | None] = mapped_column(BigID, FK("import_mapping_profiles.id"))
    status: Mapped[str] = mapped_column(
        E("VALIDATED", "COMMITTED", "PARTIAL", "REVERTED", "FAILED"), default="VALIDATED", nullable=False
    )
    counts: Mapped[Any] = mapped_column(JSON, nullable=True)
    duplicate_of_batch_id: Mapped[int | None] = mapped_column(BigID, FK("import_batches.id"))
    created_by: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)
    committed_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    committed_at: Mapped[datetime | None] = mapped_column(DT)
    reverted_by: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    reverted_at: Mapped[datetime | None] = mapped_column(DT)
    revert_reason: Mapped[str | None] = mapped_column(String(500))


class ImportRow(Base):
    __tablename__ = "import_rows"
    __table_args__ = (UniqueConstraint("batch_id", "row_no"),)
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(BigID, FK("import_batches.id"), nullable=False)
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[Any] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(E("OK", "WARNING", "ERROR", "SKIPPED", "COMMITTED"), nullable=False)
    messages: Mapped[Any] = mapped_column(JSON, nullable=True)
    matched_enrollment_id: Mapped[int | None] = mapped_column(BigID, FK("enrollments.id"))


# ======================================================================== H. audit + sync (2)
class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index(None, "entity", "entity_id"),
        Index(None, "edition_id", "created_at"),
        Index(None, "actor_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigID, primary_key=True, autoincrement=True)
    edition_id: Mapped[int | None] = mapped_column(BigID, FK("editions.id"))
    actor_id: Mapped[int | None] = mapped_column(BigID, FK("users.id"))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64))
    before_json: Mapped[Any] = mapped_column(JSON, nullable=True)
    after_json: Mapped[Any] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500))
    request_id: Mapped[str | None] = mapped_column(String(36))
    ip: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


class SyncOperation(Base):
    __tablename__ = "sync_operations"
    __table_args__ = (
        Index(None, "batch_id"),
        Index(None, "user_id", "created_at"),
        Index(None, "round_id", "created_at"),
    )
    op_id: Mapped[str] = mapped_column(UUID36, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigID, FK("users.id"), nullable=False)
    batch_id: Mapped[str] = mapped_column(UUID36, nullable=False)
    round_id: Mapped[int] = mapped_column(BigID, FK("rounds.id"), nullable=False)
    session_id: Mapped[int | None] = mapped_column(BigID, FK("test_sessions.id"))
    kind: Mapped[str] = mapped_column(
        E(
            "RESULT_SET", "RESULT_CLEAR", "PENALTY_PROPOSE", "PENALTY_EDIT", "PENALTY_WITHDRAW", "PENALTY_CONFIRM",
            "PENALTY_REJECT", "PENALTY_OVERRIDE", "PENALTY_REOPEN", "REMARK_ADD", "REMARK_EDIT", "REMARK_WITHDRAW",
        ),
        nullable=False,
    )
    target_key: Mapped[str] = mapped_column(String(120), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(E("APPLIED", "CONFLICT", "REJECTED"), nullable=False)
    outcome_code: Mapped[str | None] = mapped_column(String(48))
    result: Mapped[Any] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow, nullable=False)


ALL_TABLES = sorted(Base.metadata.tables)
