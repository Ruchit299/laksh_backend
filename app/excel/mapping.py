"""Column header -> meaning mapping for participant and result sheets (tolerant synonyms)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services.common import norm

PARTICIPANT_HEADERS: dict[str, list[str]] = {
    "name": ["NAME", "FULL NAME", "PARTICIPANT NAME", "PARTICIPANT", "STUDENT NAME", "PLAYER NAME", "NAME OF PLAYER",
             "NAME OF STUDENT", "NAME OF PARTICIPANT", "ATHLETE", "ATHLETE NAME"],
    "gender": ["GENDER", "SEX", "M F", "MALE FEMALE"],
    "college": ["COLLEGE", "COLLEGE NAME", "INSTITUTE", "INSTITUTION", "NAME OF COLLEGE", "INSTITUTE NAME"],
    "reg_no": ["REG NO", "REGISTRATION NO", "REGISTRATION NUMBER", "REGNO", "REG NUMBER", "REGISTRATION"],
    "dob": ["DOB", "DATE OF BIRTH", "BIRTH DATE"],
    "phone": ["PHONE", "MOBILE", "CONTACT", "MOBILE NO", "PHONE NO", "CONTACT NO", "MOBILE NUMBER", "PHONE NUMBER"],
    "email": ["EMAIL", "E MAIL", "EMAIL ID", "MAIL", "E MAIL ID"],
    "sr_no": ["SR NO", "SR", "S NO", "SNO", "SERIAL NO", "SL NO", "NO"],
}

RESULT_SPECIAL: dict[str, list[str]] = {
    "enrollment_id": ["ENROLLMENT ID", "ENROLLMENTID", "ENROLLMENT_ID"],
    "name": PARTICIPANT_HEADERS["name"],
    "reg_no": PARTICIPANT_HEADERS["reg_no"],
    "college": PARTICIPANT_HEADERS["college"],
    "sr_no": PARTICIPANT_HEADERS["sr_no"],
    "total": ["TOTAL", "TOTAL TIME", "GRAND TOTAL", "TOTAL SEC"],
    "remarks": ["REMARKS", "REMARK", "NOTE", "NOTES", "COMMENTS", "COMMENT"],
    "category": ["CATEGORY", "CAT"],
    "gender": PARTICIPANT_HEADERS["gender"],
}

# Known Laksh task names as written on the paper sheets (keyed by our task codes / name keys)
TASK_SYNONYMS: dict[str, list[str]] = {
    "M60": ["60 MT", "60M", "60 M", "60 METER", "60 METRE", "60 MTR", "60MT", "60 METERS", "60 MTS", "60 MTRS"],
    "SR": ["SHUTTLE RUN", "SHUTTLE RUN 6X10", "SHUTTLE", "6X10", "SHUTTLE RUN 6 X 10", "SHUTTLE 6X10"],
    "VD": ["V DRILL", "VDRILL", "V DRILLS"],
    "SITUP": ["SITUP", "SIT UP", "SIT UPS", "SITUPS"],
    "PUSHUP": ["PUSHUP", "PUSH UP", "PUSH UPS", "PUSHUPS"],
    "SBJ": ["SBJ", "STANDING BROAD JUMP", "BROAD JUMP", "S B J"],
    "COORD": ["COORDINATION", "COORDINATION TEST", "CO ORDINATION", "CO ORDINATION TEST", "COORD"],
}

UNIT_WORDS = r"\((?:S|SEC|SECS|SECOND|SECONDS|REPS|REP|M|MTR|METRES|METERS|GRADE|PTS|POINTS|NOS|NO)\)"
SUB_GAME = re.compile(r"^SUB\s*GAME\s*(\d+)$")


def header_key(h) -> str:
    t = norm(h)
    t = re.sub(UNIT_WORDS, " ", t)
    t = re.sub(r"[^A-Z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _special_index(table: dict[str, list[str]]) -> dict[str, str]:
    out = {}
    for target, syns in table.items():
        for s in syns:
            out.setdefault(header_key(s), target)
    return out


PARTICIPANT_INDEX = _special_index(PARTICIPANT_HEADERS)
RESULT_INDEX = _special_index(RESULT_SPECIAL)


@dataclass
class ColumnMap:
    col: int
    header: str
    target: str | None = None  # name|reg_no|college|sr_no|total|remarks|enrollment_id|category|gender|task|ignore
    task_id: int | None = None
    auto: bool = True
    note: str | None = None

    def as_dict(self) -> dict:
        return {"col": self.col, "header": self.header, "target": self.target, "task_id": self.task_id,
                "auto": self.auto, "note": self.note}


@dataclass
class TaskRef:
    id: int
    code: str
    name: str
    measure: str
    unit: str
    sort_order: int
    keys: set[str] = field(default_factory=set)


def task_refs(tasks) -> list[TaskRef]:
    out = []
    for t in sorted(tasks, key=lambda x: (x.sort_order, x.id)):
        keys = {header_key(t.code), header_key(t.name)}
        keys |= {header_key(s) for s in TASK_SYNONYMS.get(t.code.upper(), [])}
        for code, syns in TASK_SYNONYMS.items():  # name of our task matches a known paper header family
            sk = {header_key(s) for s in syns}
            if header_key(t.name) in sk:
                keys |= sk
        out.append(TaskRef(t.id, t.code, t.name, t.measure, t.unit, t.sort_order, {k for k in keys if k}))
    return out


def match_task(key: str, refs: list[TaskRef]) -> tuple[TaskRef | None, str | None]:
    if not key:
        return None, None
    for r in refs:
        if key in r.keys:
            return r, None
    m = SUB_GAME.match(key)
    if m:
        n = int(m.group(1))
        if 1 <= n <= len(refs):
            return refs[n - 1], f"mapped by position (Sub Game {n} -> {refs[n - 1].name}); check"
    for r in refs:  # prefix match, e.g. "SHUTTLE RUN 6X10 SEC"
        if any(len(k) >= 4 and (key.startswith(k) or k.startswith(key) and len(key) >= 4) for k in r.keys):
            return r, None
    return None, None


def auto_map_results(headers: list, refs: list[TaskRef], override: dict | None = None) -> list[ColumnMap]:
    """override: {header_text: task_id | 'ignore' | 'name' | 'reg_no' | 'remarks' | 'total' | ...}."""
    override = {header_key(k): v for k, v in (override or {}).items()}
    by_id = {r.id: r for r in refs}
    cols: list[ColumnMap] = []
    used_tasks: set[int] = set()
    for i, h in enumerate(headers):
        text = "" if h is None else str(h).replace("\xa0", " ").strip()
        if not text:
            continue
        key = header_key(text)
        cm = ColumnMap(col=i, header=text)
        if key in override:
            v = override[key]
            cm.auto = False
            if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
                tid = int(v)
                if tid not in by_id:
                    cm.target, cm.note = None, "unknown task id"
                else:
                    cm.target, cm.task_id = "task", tid
            else:
                cm.target = str(v)
        elif key in RESULT_INDEX:
            cm.target = RESULT_INDEX[key]
        else:
            ref, note = match_task(key, refs)
            if ref and ref.id not in used_tasks:
                cm.target, cm.task_id, cm.note = "task", ref.id, note
        if cm.target == "task" and cm.task_id:
            used_tasks.add(cm.task_id)
        cols.append(cm)
    return cols


def auto_map_participants(headers: list) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, h in enumerate(headers):
        key = header_key(h) if h is not None else ""
        target = PARTICIPANT_INDEX.get(key)
        if target and target not in out:
            out[target] = i
    return out
