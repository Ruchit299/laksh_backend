"""Raw, line-by-line structural view of another project's .env (read-only).

Unlike a dotenv parser this also shows COMMENTED-OUT lines. Never prints secret
values: for each line it prints only line number, commented?, key name, and
facts. Non-secret infrastructure values (host, port, database name) are shown;
usernames/passwords/tokens/URLs credentials never are.
"""
import re
import sys
from pathlib import Path

from dotenv import dotenv_values

from common import ROOT

path = Path(sys.argv[1])
mine = dotenv_values(ROOT / ".env")


def clean(v):
    return re.sub(r"^['\"]|['\"]$", "", v.strip()).strip() if v is not None else ""


def norm(v):
    return clean(v)


NON_SECRET = re.compile(r"(HOST|PORT|DB(_)?NAME|DATABASE|DIALECT|SSL|ENV|PORT)$", re.I)
SECRET = re.compile(r"(PASS|PWD|SECRET|TOKEN|KEY|USER)", re.I)

lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
print(f"{path.name}: {len(lines)} lines")
for i, raw in enumerate(lines, 1):
    s = raw.strip()
    if not s:
        print(f"{i:3}: (blank)")
        continue
    commented = s.startswith("#")
    body = s.lstrip("#").strip()
    m = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", body)
    if not m:
        # a free-text comment: print only if it contains no '=' / credential-looking text
        print(f"{i:3}: {'comment' if commented else 'other'} (text, {len(body)} chars) -> {body[:60] if not re.search(r'[=:@]', body) else '[contains =,: or @, withheld]'}")
        continue
    key, val = m.group(1), clean(m.group(2))
    facts = [f"{'COMMENTED' if commented else 'active'}", f"key={key}"]
    is_url = bool(re.match(r"^\w+(\+\w+)?://", val))
    if is_url:
        facts.append("value is a URL (withheld)")
    elif SECRET.search(key):
        same_as_mine = None
        for mk, mv in mine.items():
            if mk == key or (SECRET.search(mk) and norm(mv) == val and val):
                same_as_mine = (norm(mv) == val) if same_as_mine is None else (same_as_mine or norm(mv) == val)
        facts.append("secret withheld")
        if key.upper().endswith("USERNAME"):
            facts.append(f"shape '<prefix>.<name>'={bool(re.fullmatch(r'[A-Za-z0-9]{8,20}\.[A-Za-z0-9_]+', val))}")
        facts.append(f"length_class={'empty' if not val else 'set'}")
        if key.upper().endswith(("USERNAME", "PASSWORD")):
            mine_val = norm(mine.get(key)) if mine.get(key) else None
            facts.append(f"equals our Python project's {key}={val == mine_val if mine_val else 'n/a'}")
    else:
        facts.append(f"value={val}")
    print(f"{i:3}: " + " | ".join(facts))
