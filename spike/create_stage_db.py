"""One-off: create the `laksh-stage` database (if missing) and point backend/.env at it.

Steps stop at the first failure. The only SQL that changes anything is a single
CREATE DATABASE IF NOT EXISTS, executed only when the database is absent.
No tables are created. Credentials are never printed.
"""
import re
import sys
from pathlib import Path

import certifi
import pymysql
from dotenv import dotenv_values

from common import ROOT, describe_exc

NODE_ENV = Path(r"D:\Demos\FMS\PFT_Management_System_BKD\.env")
PY_ENV = ROOT / ".env"
TARGET_DB = "laksh-stage"
PORT = 3306


def clean(v):  # identical to the Node project's clean()
    return re.sub(r"^['\"]|['\"]$", "", v.strip()).strip() if v else None


def step(n, status, msg):
    print(f"[{status:7}] {n}: {msg}")


def fail(n, msg):
    step(n, "FAIL", msg)
    print("Stopped. No further steps were run.")
    sys.exit(1)


# ---- 1. read the Node project's ACTIVE TiDB config (dotenv ignores commented lines) ----
node = dotenv_values(NODE_ENV)
host, user, pwd = clean(node.get("DB_HOST")), clean(node.get("DB_USERNAME")), clean(node.get("DB_PASSWORD"))
if not (host and user and pwd):
    fail("1 read Node TiDB config", "DB_HOST / DB_USERNAME / DB_PASSWORD not all active in the Node .env")
if not host.endswith(".tidbcloud.com"):
    fail("1 read Node TiDB config", f"active DB_HOST is not a TiDB Cloud host ({host}); refusing to use the local MySQL config")
step("1 read Node TiDB config", "PASS", f"host={host} | port={PORT} | username shape ok={bool(re.fullmatch(r'[A-Za-z0-9]{8,20}[.][A-Za-z0-9_]+', user))} | password set=True")

# ---- 2. connect (no database selected) with verified TLS + hostname ----
try:
    conn = pymysql.connect(
        host=host, port=PORT, user=user, password=pwd,
        ssl={"ca": certifi.where()}, ssl_verify_cert=True, ssl_verify_identity=True,
        connect_timeout=15, read_timeout=20, write_timeout=20, autocommit=True,
    )
except Exception as e:  # noqa: BLE001
    msg = describe_exc(e)
    for s in (user, pwd):
        msg = msg.replace(s, "<secret>")
    fail("2 connect (TLS verified)", msg)
cur = conn.cursor()
cur.execute("SHOW STATUS LIKE 'Ssl_cipher'")
step("2 connect (TLS verified)", "PASS", f"authenticated; cipher={cur.fetchone()[1]}")

# ---- 3. check existence, create only if missing ----
cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (TARGET_DB,))
exists = cur.fetchone() is not None
if exists:
    step("3 database", "PASS", f"`{TARGET_DB}` already exists - using it unchanged (no CREATE executed)")
else:
    try:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{TARGET_DB}`")
    except Exception as e:  # noqa: BLE001
        fail("3 database", "CREATE DATABASE failed: " + describe_exc(e))
    cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (TARGET_DB,))
    if cur.fetchone() is None:
        fail("3 database", "CREATE reported success but the database is not visible")
    step("3 database", "PASS", f"`{TARGET_DB}` created")
cur.execute("SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (TARGET_DB,))
cs, coll = cur.fetchone()
cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s", (TARGET_DB,))
step("3 database", "INFO", f"charset={cs} collation={coll} tables={cur.fetchone()[0]}")
conn.close()

# ---- 4. update backend/.env (only the needed keys) ----
text = PY_ENV.read_bytes().decode("utf-8")  # raw: keeps the file's existing line endings
mine = dotenv_values(PY_ENV)
wanted = {"DB_HOST": host, "DB_USERNAME": user, "DB_PASSWORD": pwd, "DB_PORT": str(PORT), "DB_DATABASE": TARGET_DB}
quoted = {"DB_USERNAME", "DB_PASSWORD", "DB_DATABASE"}  # keep the file's existing quoting style
changed, unchanged = [], []
for key, val in wanted.items():
    if clean(mine.get(key)) == val:
        unchanged.append(key)
        continue
    if "'" in val:
        fail("4 update backend/.env", f"value for {key} contains a single quote; refusing to write it unescaped")
    new_line = f"{key}='{val}'" if key in quoted else f"{key}={val}"
    text, n = re.subn(rf"(?m)^{key}=.*?(\r?)$", lambda m: new_line + m.group(1), text)
    if n != 1:
        fail("4 update backend/.env", f"expected exactly one {key}= line, found {n}; nothing written")
    changed.append(key)
if changed:
    PY_ENV.write_text(text, encoding="utf-8", newline="")
check = dotenv_values(PY_ENV)
ok = all(clean(check.get(k)) == v for k, v in wanted.items())
step("4 update backend/.env", "PASS" if ok else "FAIL", f"changed keys: {changed or 'none'} | already correct: {unchanged}")
if not ok:
    sys.exit(1)
