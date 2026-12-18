"""Readiness checks. round_readiness() gates POST /rounds/{id}/open (called lazily by the rounds domain).

Each issue is {"code", "message", ...}. Empty list = ready.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.engine.validate import decision_issues, rule_issues, validate_profile
from app.models import Category, Round
from app.domains.scoring import service as sv


def round_readiness(db: Session, round: Round) -> list[dict]:  # noqa: A002 - name fixed by contract
    issues: list[dict] = []
    row = sv.current_profile(db, round.id)
    tasks = sv.task_specs(db, round.id)
    if not tasks:
        issues.append({"code": "NO_TASKS", "message": "The round has no tasks"})
    if row is None:
        issues.append({"code": "PROFILE_MISSING", "message": "No scoring profile has been created"})
        profile = None
    else:
        profile = sv.profile_spec(row)
        issues += validate_profile(profile, tasks)
        issues += decision_issues(profile, tasks)
    for rule_row, spec in zip(sv.current_rules(db, round.id), sv.rule_specs(db, sv.current_rules(db, round.id)),
                              strict=True):
        task = tasks.get(spec.task_id) if spec.task_id else None
        if spec.target == "TASK" and task is None:
            issues.append({"code": "VALIDATION_FAILED", "message": f"{spec.code}: task is not in this round",
                           "rule_id": rule_row.id})
            continue
        for i in rule_issues(spec, task, profile):
            issues.append({**i, "rule_id": rule_row.id})
    return issues


def approval_readiness(db: Session, round: Round, category: Category) -> list[dict]:  # noqa: A002
    from app.domains.qualification.service import category_decisions

    _, blockers = category_decisions(db, round, category)
    return blockers
