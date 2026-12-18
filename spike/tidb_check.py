"""READ-ONLY TiDB connectivity and capability check.

Runs SELECT / SHOW statements only. Creates nothing and changes nothing.
Credentials are read from environment variables and never printed.
"""
import time

import certifi
import pymysql

from common import Results, describe_exc, env

R = Results("tidb_check")


def main():
    missing = [k for k in ("DB_HOST", "DB_USERNAME", "DB_PASSWORD", "DB_DATABASE") if not env(k)]
    if missing:
        R.add("env", "BLOCKED", f"missing env vars: {missing}")
        R.save()
        return

    t = time.perf_counter()
    try:
        conn = pymysql.connect(
            host=env("DB_HOST"),
            port=int(env("DB_PORT", "4000")),
            user=env("DB_USERNAME"),
            password=env("DB_PASSWORD"),
            database=env("DB_DATABASE"),
            ssl={"ca": certifi.where()},
            connect_timeout=20,
            read_timeout=20,
            autocommit=True,
        )
    except Exception as e:  # noqa: BLE001
        R.add("connect (TLS)", "FAIL", describe_exc(e))
        R.save()
        return
    R.add("connect (TLS)", "PASS", f"{(time.perf_counter() - t) * 1000:.0f} ms")

    cur = conn.cursor()

    def q(sql):
        cur.execute(sql)
        return cur.fetchall()

    try:
        R.add("server version", "INFO", str(q("SELECT VERSION()")[0][0]))
        R.add("database selected", "INFO", "yes" if q("SELECT DATABASE()")[0][0] else "no")

        lat = []
        for _ in range(10):
            s = time.perf_counter()
            q("SELECT 1")
            lat.append((time.perf_counter() - s) * 1000)
        R.add("round-trip latency", "INFO", f"min {min(lat):.0f} / avg {sum(lat)/len(lat):.0f} / max {max(lat):.0f} ms (10x SELECT 1)")

        for var in ("tidb_enable_foreign_key", "foreign_key_checks", "tidb_enable_noop_functions"):
            rows = q(f"SHOW VARIABLES LIKE '{var}'")
            R.add(f"variable {var}", "INFO", str(rows[0][1]) if rows else "not present")

        R.add("sql_mode", "INFO", str(q("SELECT @@sql_mode")[0][0]))
        R.add("charset/collation", "INFO", f"{q('SELECT @@character_set_database')[0][0]} / {q('SELECT @@collation_database')[0][0]}")
        R.add("isolation", "INFO", str(q("SELECT @@transaction_isolation")[0][0]))
        R.add("max_allowed_packet", "INFO", str(q("SELECT @@max_allowed_packet")[0][0]))

        tables = [r[0] for r in q("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE() ORDER BY 1")]
        R.add("existing tables in test DB", "INFO", f"{len(tables)}: {tables[:30]}")
    except Exception as e:  # noqa: BLE001
        R.add("queries", "FAIL", describe_exc(e))
    finally:
        conn.close()
    R.save()


if __name__ == "__main__":
    main()
