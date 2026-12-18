"""Per-category ranking: final value in the result direction, then the CONFIGURED tie-break keys only.

There is no default tie-break order (decision D6): equal rows share a rank (competition ranking 1,1,3) and a
tie_group. provisional(): IN / OUT / TIE_AT_CUT for a qualify count N.
"""
from __future__ import annotations

from decimal import Decimal

from app.engine.types import Evaluation, ProfileSpec, RankRow, TaskSpec

_WORST = (1, Decimal(0))


def _dir(v: Decimal | None, better: str):
    if v is None:
        return _WORST
    return (0, v if better == "LOWER" else -v)


def sort_key(e: Evaluation, profile: ProfileSpec, tasks: dict[int, TaskSpec]) -> tuple:
    key = [_dir(e.final, profile.result_better)]
    for tb in profile.tiebreak or ():
        if tb.get("type") == "task":
            tid = int(tb["task_id"])
            to = e.tasks.get(tid)
            v = to.adjusted.value if to and to.adjusted is not None else None
            key.append(_dir(v, tasks[tid].better if tid in tasks else "LOWER"))
        elif tb.get("type") == "raw_total":
            key.append(_dir(e.raw_total, profile.result_better))
    return tuple(key)


def rank_category(evals: list[Evaluation], profile: ProfileSpec, tasks: dict[int, TaskSpec]) -> list[RankRow]:
    ranked = [e for e in evals if e.outcome == "RANKED"]
    keyed = sorted(((sort_key(e, profile, tasks), e) for e in ranked), key=lambda x: (x[0], x[1].enrollment_id))
    rows: list[RankRow] = []
    group_no = 0
    i = 0
    while i < len(keyed):
        j = i
        while j + 1 < len(keyed) and keyed[j + 1][0] == keyed[i][0]:
            j += 1
        size = j - i + 1
        tie = None
        if size > 1:
            group_no += 1
            tie = group_no
        for k in range(i, j + 1):
            key, e = keyed[k]
            trace = [{"key": "final", "value": str(e.final)}]
            for tb, part in zip(profile.tiebreak or (), key[1:], strict=False):
                trace.append({"key": tb, "value": None if part == _WORST else str(abs(part[1]))})
            rows.append(RankRow(e.enrollment_id, i + 1, tie, trace))
        i = j + 1
    return rows


def provisional(rows: list[RankRow], qualify_count: int | None) -> list[RankRow]:
    """IN when the whole equal group fits within N, TIE_AT_CUT when a group straddles the cut, else OUT."""
    if qualify_count is None:
        for r in rows:
            r.provisional = "OUT"
        return rows
    sizes: dict[int, int] = {}
    for r in rows:
        sizes[r.rank_no] = sizes.get(r.rank_no, 0) + 1
    for r in rows:
        last = r.rank_no + sizes[r.rank_no] - 1
        if last <= qualify_count:
            r.provisional = "IN"
        elif r.rank_no <= qualify_count:
            r.provisional = "TIE_AT_CUT"
        else:
            r.provisional = "OUT"
    return rows
