"""Staged, READ-ONLY TiDB Cloud connection diagnostic.

Stages are reported separately so the failing layer is obvious:
  1 CONFIG  2 DNS  3 TCP (per IP)  4 SERVER-GREETING (MySQL handshake, no credentials)
  5 TLS+AUTH (PyMySQL, TLS verified against certifi, hostname verified)
  6 DATABASE selection  7 SQL (SELECT 1 + read-only metadata)

Never prints credentials or the connection URL. Executes no DDL/DML.
"""
import socket
import ssl
import time

import certifi
import pymysql

from common import Results, describe_exc, env

R = Results("tidb_diagnose")
TIMEOUT = 8


def stage(name, status, detail, **kw):
    R.add(name, status, detail, **kw)


def classify_pymysql(e: Exception):
    """Map a PyMySQL/ssl exception onto the layer that failed."""
    code = e.args[0] if getattr(e, "args", None) and isinstance(e.args[0], int) else None
    if isinstance(e, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e):
        return "TLS (certificate verification)"
    if isinstance(e, ssl.SSLError) or "SSL" in str(e).upper() and code in (None, 2013, 2026):
        return "TLS (handshake)"
    return {
        2003: "TCP (cannot connect)",
        2013: "HANDSHAKE (connection dropped mid-handshake: TLS/IP-allowlist/proxy)",
        2006: "HANDSHAKE (server went away)",
        2026: "TLS (MySQL SSL error)",
        1045: "AUTHENTICATION (user/password/username format)",
        1044: "DATABASE (user lacks access to database)",
        1049: "DATABASE (unknown database name)",
        1142: "PRIVILEGE (command denied)",
    }.get(code, f"UNCLASSIFIED (errno={code})")


def main():
    # 1 CONFIG
    missing = [k for k in ("DB_HOST", "DB_PORT", "DB_USERNAME", "DB_PASSWORD", "DB_DATABASE") if not env(k)]
    if missing:
        stage("1 CONFIG", "FAIL", f"missing: {missing}")
        R.save()
        return
    host, port, db = env("DB_HOST"), int(env("DB_PORT")), env("DB_DATABASE")
    stage("1 CONFIG", "PASS", f"all 5 variables present; port={port}")

    # 2 DNS
    t = time.perf_counter()
    try:
        ips = sorted({i[4][0] for i in socket.getaddrinfo(host, port, family=socket.AF_INET, proto=socket.IPPROTO_TCP)})
        stage("2 DNS", "PASS", f"{len(ips)} IPv4 address(es): {', '.join(ips)} ({(time.perf_counter() - t) * 1000:.0f} ms)")
    except OSError as e:
        stage("2 DNS", "FAIL", describe_exc(e))
        R.save()
        return

    # 3 TCP + 4 greeting per IP
    reachable = []
    for ip in ips:
        t = time.perf_counter()
        try:
            s = socket.create_connection((ip, port), timeout=TIMEOUT)
        except ConnectionRefusedError as e:
            stage(f"3 TCP {ip}:{port}", "FAIL", f"REFUSED after {(time.perf_counter() - t) * 1000:.0f} ms (errno {getattr(e, 'winerror', e.errno)}): a RST/ICMP reject came back")
            continue
        except (socket.timeout, TimeoutError):
            stage(f"3 TCP {ip}:{port}", "FAIL", f"TIMEOUT after {TIMEOUT}s: packets silently dropped")
            continue
        except OSError as e:
            stage(f"3 TCP {ip}:{port}", "FAIL", describe_exc(e))
            continue
        stage(f"3 TCP {ip}:{port}", "PASS", f"connected in {(time.perf_counter() - t) * 1000:.0f} ms")
        reachable.append(ip)
        try:
            s.settimeout(TIMEOUT)
            data = s.recv(512)
            if len(data) > 5 and data[4] == 0x0A:
                ver = data[5:].split(b"\x00", 1)[0].decode("ascii", "replace")
                stage(f"4 GREETING {ip}", "PASS", f"MySQL protocol v10 greeting received, server version string: {ver}")
            else:
                stage(f"4 GREETING {ip}", "FAIL", f"connected but no MySQL greeting ({len(data)} bytes) - not a MySQL endpoint or intercepted")
        except Exception as e:  # noqa: BLE001
            stage(f"4 GREETING {ip}", "FAIL", describe_exc(e))
        finally:
            s.close()

    # 3b Comparison: what answers on 3306 on the same IPs? Reads ONLY the server's
    # unauthenticated greeting. No credentials are ever sent to this port.
    for ip in ips:
        try:
            s = socket.create_connection((ip, 3306), timeout=TIMEOUT)
            s.settimeout(TIMEOUT)
            data = s.recv(512)
            s.close()
            if len(data) > 5 and data[4] == 0x0A:
                end = data.index(b"\x00", 5)
                ver = data[5:end].decode("ascii", "replace")
                cap_lo = int.from_bytes(data[end + 1 + 4 + 8 + 1 : end + 1 + 4 + 8 + 1 + 2], "little")
                stage(f"3b COMPARE {ip}:3306", "INFO", f"MySQL greeting received; server version string: {ver}; advertises TLS (CLIENT_SSL)={bool(cap_lo & 0x0800)}")
            else:
                stage(f"3b COMPARE {ip}:3306", "INFO", f"TCP open, {len(data)} bytes received, not a MySQL v10 greeting")
        except Exception as e:  # noqa: BLE001
            stage(f"3b COMPARE {ip}:3306", "INFO", describe_exc(e))

    if not reachable:
        stage("5-7 DATABASE stages", "SKIPPED", "no IP accepted a TCP connection, so TLS/auth/database/SQL cannot be tested from this network")
        R.save()
        return

    # 5 TLS + AUTH (connect without selecting a database first)
    try:
        conn = pymysql.connect(
            host=host, port=port, user=env("DB_USERNAME"), password=env("DB_PASSWORD"),
            ssl={"ca": certifi.where()}, ssl_verify_cert=True, ssl_verify_identity=True,
            connect_timeout=TIMEOUT, read_timeout=TIMEOUT, write_timeout=TIMEOUT, autocommit=True,
        )
    except Exception as e:  # noqa: BLE001
        stage("5 TLS+AUTH", "FAIL", f"layer={classify_pymysql(e)} | {describe_exc(e)}")
        R.save()
        return
    stage("5 TLS+AUTH", "PASS", "TLS established with verified certificate and hostname; authentication accepted")

    cur = conn.cursor()
    try:
        cur.execute("SHOW STATUS LIKE 'Ssl_cipher'")
        row = cur.fetchone()
        stage("5b TLS in use", "PASS" if row and row[1] else "FAIL", f"cipher={row[1] if row else None}")

        # 6 DATABASE
        cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (db,))
        exact = cur.fetchone()
        cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE LOWER(SCHEMA_NAME) = LOWER(%s)", (db,))
        names = [r[0] for r in cur.fetchall()]
        stage("6 DATABASE exists (exact case)", "PASS" if exact else "FAIL", f"exact={bool(exact)}, case-insensitive matches={names}")
        if exact:
            cur.execute(f"USE `{db.replace('`', '')}`")
            stage("6b USE database", "PASS", "selected")

        # 7 SQL (read-only)
        cur.execute("SELECT 1")
        stage("7a SELECT 1", "PASS", str(cur.fetchone()[0]))
        for label, sql in (
            ("version", "SELECT VERSION()"),
            ("sql_mode", "SELECT @@sql_mode"),
            ("foreign keys supported", "SHOW VARIABLES LIKE 'tidb_enable_foreign_key'"),
            ("foreign_key_checks", "SHOW VARIABLES LIKE 'foreign_key_checks'"),
            ("max_connections", "SHOW VARIABLES LIKE 'max_connections'"),
            ("wait_timeout", "SHOW VARIABLES LIKE 'wait_timeout'"),
            ("tidb_idle_transaction_timeout", "SHOW VARIABLES LIKE 'tidb_idle_transaction_timeout'"),
        ):
            try:
                cur.execute(sql)
                r = cur.fetchone()
                stage(f"7 {label}", "INFO", str(r[-1]) if r else "not present")
            except Exception as e:  # noqa: BLE001
                stage(f"7 {label}", "INFO", describe_exc(e))
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s ORDER BY 1", (db,))
        tbls = [r[0] for r in cur.fetchall()]
        stage("7 tables currently in database", "INFO", f"{len(tbls)}: {tbls[:30]}")
    except Exception as e:  # noqa: BLE001
        stage("6/7 SQL", "FAIL", f"layer={classify_pymysql(e)} | {describe_exc(e)}")
    finally:
        conn.close()
    R.save()


if __name__ == "__main__":
    main()
