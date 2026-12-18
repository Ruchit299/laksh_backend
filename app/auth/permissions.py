"""Role -> permission map (blueprint section 8). 'S' = granted only inside the user's scopes."""
from __future__ import annotations

ROLES = [
    ("SUPER_ADMIN", "Super Admin", 1),
    ("EVENT_COORDINATOR", "Event Coordinator", 2),
    ("COACH", "Coach / Reviewer", 3),
    ("SCORE_ENTRY", "Score Entry Operator", 4),
    ("RESULT_VIEWER", "Result Viewer", 5),
    ("OBSERVER", "Read-only Observer", 6),
]

ALL_PERMISSIONS = [
    "users.manage", "edition.manage", "masterdata.manage", "participants.manage", "participants.contact",
    "participants.read", "rounds.manage", "sessions.manage", "sessions.read", "results.enter", "results.import",
    "results.correct", "results.read", "results.recalculate", "remarks.write", "penalties.review",
    "qualification.decide", "rounds.lock", "rounds.reopen", "rankings.read", "reports.read", "leaderboard.read",
    "dashboard.read", "files.upload", "files.read", "files.delete", "files.purge", "admin.storage",
    "admin.settings", "admin.backup", "audit.read",
]

F, S = "full", "scoped"

ROLE_PERMS: dict[str, dict[str, str]] = {
    "SUPER_ADMIN": {p: F for p in ALL_PERMISSIONS},
    "EVENT_COORDINATOR": {
        "edition.manage": F, "masterdata.manage": F, "participants.manage": F, "participants.contact": F,
        "participants.read": F, "rounds.manage": F, "sessions.manage": F, "sessions.read": F,
        "results.enter": F, "results.import": F, "results.correct": F, "results.read": F,
        "results.recalculate": F, "remarks.write": F, "rounds.lock": F, "rankings.read": F, "reports.read": F,
        "leaderboard.read": F, "dashboard.read": F, "files.upload": F, "files.read": F, "files.delete": F,
        "audit.read": F,
    },
    "COACH": {
        "participants.read": F, "sessions.read": F, "results.enter": S, "results.import": S, "results.correct": S,
        "results.read": F, "results.recalculate": F, "remarks.write": S, "penalties.review": S,
        "qualification.decide": S, "rankings.read": F, "reports.read": F, "leaderboard.read": F,
        "dashboard.read": F, "files.upload": S, "files.read": S,
    },
    "SCORE_ENTRY": {
        "participants.read": S, "sessions.read": S, "results.enter": S, "results.import": S, "results.read": S,
        "remarks.write": S, "leaderboard.read": F, "dashboard.read": F, "files.upload": S, "files.read": S,
    },
    "RESULT_VIEWER": {
        "participants.read": F, "results.read": F, "rankings.read": F, "reports.read": F,
        "leaderboard.read": F, "dashboard.read": F,
    },
    "OBSERVER": {"leaderboard.read": F, "dashboard.read": F},
}

assert all(p in ALL_PERMISSIONS for perms in ROLE_PERMS.values() for p in perms)
