"""Read-only network diagnostics for the TiDB endpoint.

Compares how refusals / timeouts behave to tell WHERE a block happens, and
determines the public outbound IP without printing it in full.
"""
import ipaddress
import socket
import statistics
import time
from urllib.parse import urlparse

import httpx

from common import RESULTS_DIR, Results, describe_exc, env

R = Results("net_diag")


def tcp_probe(ip, port, timeout=5.0):
    t = time.perf_counter()
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.close()
        return "OPEN", (time.perf_counter() - t) * 1000, ""
    except ConnectionRefusedError as e:
        return "REFUSED", (time.perf_counter() - t) * 1000, f"errno={getattr(e, 'winerror', e.errno)}"
    except (socket.timeout, TimeoutError):
        return "TIMEOUT", (time.perf_counter() - t) * 1000, ""
    except OSError as e:
        return "ERROR", (time.perf_counter() - t) * 1000, f"errno={getattr(e, 'winerror', e.errno)}"


def mask_ip(ip: str) -> str:
    parts = ip.split(".")
    return ".".join(parts[:2] + ["x", "x"]) if len(parts) == 4 else "masked"


def main():
    host = env("DB_HOST")
    port = int(env("DB_PORT", "4000"))
    ips = sorted({i[4][0] for i in socket.getaddrinfo(host, port, family=socket.AF_INET, proto=socket.IPPROTO_TCP)})
    R.add("DNS (system resolver) IPv4", "INFO", ", ".join(ips))
    try:
        v6 = sorted({i[4][0] for i in socket.getaddrinfo(host, port, family=socket.AF_INET6, proto=socket.IPPROTO_TCP)})
        R.add("DNS IPv6", "INFO", ", ".join(v6) or "none")
    except OSError:
        R.add("DNS IPv6", "INFO", "no AAAA records")

    # Baselines: how long does a refusal take vs a normal connect elsewhere?
    sup = urlparse(env("SUPABASE_URL")).netloc
    base = []
    for _ in range(3):
        st, ms, _ = tcp_probe(sup, 443)
        base.append(ms)
    R.add("baseline TCP connect to Supabase:443", "INFO", f"median {statistics.median(base):.0f} ms (this network's normal round trip to a cloud host)")

    for ip in ips:
        for p in (port, 3306, 443):
            res = [tcp_probe(ip, p, timeout=5) for _ in range(3)]
            states = {r[0] for r in res}
            med = statistics.median(r[1] for r in res)
            R.add(f"TCP {ip}:{p}", "INFO", f"{'/'.join(sorted(states))}, median {med:.0f} ms {res[0][2]}")

    # Public IP, never printed in full
    try:
        with httpx.Client(timeout=10) as c:
            pub = c.get("https://api.ipify.org").text.strip()
        ipaddress.ip_address(pub)
        a = ipaddress.ip_address(pub)
        (RESULTS_DIR / "public_ip.txt").write_text(pub + "\n", encoding="utf-8")
        R.add("public outbound IPv4", "INFO", f"{mask_ip(pub)} (full value saved only in spike/results/public_ip.txt, git-ignored); is_private={a.is_private}, is_cgnat={a in ipaddress.ip_network('100.64.0.0/10')}")
    except Exception as e:  # noqa: BLE001
        R.add("public outbound IPv4", "FAIL", describe_exc(e))
    R.save()


if __name__ == "__main__":
    main()
