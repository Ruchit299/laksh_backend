"""Free-text coach remarks -> structured penalty PROPOSALS using the edition's penalty aliases.

Examples from the 2023 sheets: "1 MISS TOUCH SR", "INSIDE CONE(VD)", "SIDWAYS".
Only the penalty type, count and task hint are extracted. Values are NEVER assigned here; they come from the
round's penalty rules after a coach confirms the proposal.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PenaltyAlias, PenaltyType
from app.services.common import norm

SPLIT = re.compile(r"[,;/+\n|]|\s&\s|\sAND\s")


def _clean(t: str) -> str:
    t = re.sub(r"[^A-Z0-9 ]+", " ", norm(t))
    return re.sub(r"\s+", " ", t).strip()


@dataclass
class AliasInfo:
    penalty_type_id: int
    label: str
    alias_key: str
    task_hint_id: int | None


def load_aliases(db: Session, edition_id: int) -> list[AliasInfo]:
    rows = db.execute(
        select(PenaltyAlias, PenaltyType.label).join(PenaltyType, PenaltyType.id == PenaltyAlias.penalty_type_id)
        .where(PenaltyAlias.edition_id == edition_id)
    ).all()
    out = [AliasInfo(a.penalty_type_id, label, _clean(a.alias), a.task_hint_id) for a, label in rows]
    # also accept the penalty type code/label itself as an alias
    for pt in db.scalars(select(PenaltyType).where(PenaltyType.edition_id == edition_id)):
        for text in (pt.code, pt.label):
            k = _clean(text)
            if k and all(k != a.alias_key for a in out):
                out.append(AliasInfo(pt.id, pt.label, k, None))
    out.sort(key=lambda a: -len(a.alias_key))  # longest alias wins
    return out


def task_hint_index(tasks) -> dict[str, int]:
    idx: dict[str, int] = {}
    for t in tasks:
        idx.setdefault(_clean(t.code), t.id)
        words = _clean(t.name).split()
        if words:
            initials = "".join(w[0] for w in words if not w[0].isdigit())
            if len(initials) >= 2:
                idx.setdefault(initials, t.id)
            idx.setdefault(_clean(t.name), t.id)
    return idx


def parse_remarks(text: str | None, aliases: list[AliasInfo], hints: dict[str, int]) -> tuple[list[dict], list[str]]:
    parsed: list[dict] = []
    unknown: list[str] = []
    if not text or not str(text).strip():
        return parsed, unknown
    raw = str(text).replace("\xa0", " ")
    for frag in SPLIT.split(raw.upper()):
        original = frag.strip()
        if not original:
            continue
        # task hint in parentheses e.g. "INSIDE CONE(VD)"
        hint_id = None
        for m in re.finditer(r"\(([^)]*)\)", original):
            k = _clean(m.group(1))
            if k in hints:
                hint_id = hints[k]
        f = _clean(original)
        count = 1
        m = re.match(r"^(\d{1,2})\s+(.*)$", f) or re.match(r"^(\d{1,2})([A-Z].*)$", f)
        if m:
            count, f = int(m.group(1)), m.group(2).strip()
        m = re.match(r"^(.*?)\s*X\s*(\d{1,2})$", f)
        if m:
            f, count = m.group(1).strip(), int(m.group(2))
        if count < 1:
            count = 1
        padded = f" {f} "
        match = next((a for a in aliases if a.alias_key and f" {a.alias_key} " in padded), None)
        if match is None:
            unknown.append(original)
            continue
        rest = padded.replace(f" {match.alias_key} ", " ").split()
        if hint_id is None:
            for w in rest:
                if w in hints:
                    hint_id = hints[w]
        parsed.append({
            "penalty_type_id": match.penalty_type_id, "label": match.label,
            "task_id": hint_id if hint_id is not None else match.task_hint_id,
            "count": min(count, 99), "source_text": original[:500],
        })
    return parsed, unknown
