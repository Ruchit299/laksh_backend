"""Supabase reachability probe using ONLY the public publishable key.

Tells us whether the project is active (not paused) and whether anonymous
callers can see storage buckets. No secret key needed.
"""
import httpx

from common import Results, describe_exc, env

R = Results("supabase_probe")


def main():
    url = env("SUPABASE_URL").rstrip("/")
    pub = env("SUPABASE_PUBLISHABLE_KEY")
    if not url or not pub:
        R.add("env", "BLOCKED", "SUPABASE_URL / SUPABASE_PUBLISHABLE_KEY missing")
        R.save()
        return
    headers = {"apikey": pub}
    with httpx.Client(timeout=20) as c:
        try:
            r = c.get(f"{url}/auth/v1/health", headers=headers)
            R.add("project active (auth health)", "PASS" if r.status_code == 200 else "FAIL", f"HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            R.add("project active (auth health)", "FAIL", describe_exc(e))

        try:
            r = c.get(f"{url}/storage/v1/bucket", headers=headers)
            n = len(r.json()) if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json") else None
            R.add("anonymous bucket listing", "INFO", f"HTTP {r.status_code}, buckets visible to anon: {n}")
        except Exception as e:  # noqa: BLE001
            R.add("anonymous bucket listing", "FAIL", describe_exc(e))
    R.save()


if __name__ == "__main__":
    main()
