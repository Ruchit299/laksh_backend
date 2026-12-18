"""Compare the Node project's .env with this project's .env WITHOUT printing secrets.

Read-only. Prints key NAMES, non-secret host/port/database, and booleans for
secret equality. Never prints usernames, passwords, tokens or URLs.
"""
import re
from pathlib import Path

from dotenv import dotenv_values

from common import ROOT, Results

R = Results("compare_env")
NODE_ENV = Path(r"D:\Demos\FMS\PFT_Management_System_BKD\.env")


def clean(v):
    """Mirror the Node project's clean(): trim, strip one leading/trailing quote, trim."""
    if v is None:
        return None
    return re.sub(r"^['\"]|['\"]$", "", v.strip()).strip()


def main():
    node = dotenv_values(NODE_ENV)
    mine = dotenv_values(ROOT / ".env")
    R.add("Node .env key names", "INFO", ", ".join(sorted(node.keys())))
    R.add("Python .env key names", "INFO", ", ".join(sorted(mine.keys())))

    url_like = [k for k, v in node.items() if v and re.match(r"^\w+(\+\w+)?://", clean(v) or "")]
    R.add("Node .env holds a full connection URL?", "INFO", f"{bool(url_like)} (keys: {url_like})" if url_like else "False")

    n_host = clean(node.get("DB_HOST"))
    m_host = clean(mine.get("DB_HOST"))
    n_port = clean(node.get("DB_PORT"))
    n_db = clean(node.get("DB_DBNAME")) or clean(node.get("DB_DATABASE"))
    m_db = clean(mine.get("DB_DATABASE"))
    R.add("Node DB_HOST (non-secret)", "INFO", str(n_host))
    R.add("Node DB_PORT", "INFO", str(n_port) if n_port else "NOT SET (mysql2 default 3306 applies)")
    R.add("Node database name", "INFO", str(n_db))
    R.add("Node DB_DIALECT", "INFO", str(clean(node.get("DB_DIALECT")) or "default 'mysql'"))
    R.add("same host as Python project", "PASS" if n_host == m_host else "FAIL", str(n_host == m_host))
    R.add("same port as Python project", "PASS" if n_port == clean(mine.get("DB_PORT")) else "FAIL", f"node={n_port!r} python={clean(mine.get('DB_PORT'))!r}")
    R.add("same database name", "PASS" if n_db == m_db else "FAIL", f"node={n_db!r} python={m_db!r}")

    nu, mu = clean(node.get("DB_USERNAME")), clean(mine.get("DB_USERNAME"))
    shape = lambda u: bool(u and re.fullmatch(r"[A-Za-z0-9]{8,20}\.[A-Za-z0-9_]+", u))
    R.add("Node username has '<prefix>.<name>' shape", "INFO", str(shape(nu)))
    R.add("same username value", "INFO", str(nu == mu) + (" (same prefix: " + str(nu.split('.')[0] == mu.split('.')[0]) + ")" if nu and mu and '.' in nu and '.' in mu else ""))
    R.add("same password value", "INFO", str(clean(node.get("DB_PASSWORD")) == clean(mine.get("DB_PASSWORD"))))

    gi = (D := Path(r"D:\Demos\FMS\.gitignore")).read_text(encoding="utf-8", errors="ignore").splitlines() if Path(r"D:\Demos\FMS\.gitignore").exists() else []
    R.add("Node .env ignored by parent .gitignore", "INFO", str(any(re.fullmatch(r"\.env(\*|\.\*)?|/?PFT_Management_System_BKD/\.env|\*\*/\.env", l.strip()) for l in gi)))
    R.save()


if __name__ == "__main__":
    main()
