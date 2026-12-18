"""Targeted re-test of signed-URL integrity (the earlier tamper test hit the wrong URL part)."""
import uuid
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx
from supabase import ClientOptions, create_client

from common import Results, describe_exc, env

R = Results("signed_url_tamper")


def replace_query(u: str, **changes) -> str:
    p = urlparse(u)
    q = {k: v[0] for k, v in parse_qs(p.query).items()}
    q.update(changes)
    return urlunparse(p._replace(query=urlencode(q)))


def main():
    url, secret, bucket = env("SUPABASE_URL"), env("SUPABASE_SECRET_KEY"), env("SUPABASE_BUCKET", "project-documents-spike")
    sb = create_client(url, secret, options=ClientOptions(storage_client_timeout=30))
    fb = sb.storage.from_(bucket)
    pre = f"spike-tamper-{uuid.uuid4().hex[:10]}"
    ka, kb = f"{pre}/a.txt", f"{pre}/b.txt"
    try:
        fb.upload(ka, b"AAAA", {"content-type": "text/plain"})
        fb.upload(kb, b"BBBB", {"content-type": "text/plain"})
        ua = (fb.create_signed_url(ka, 300).get("signedUrl"))
        token = parse_qs(urlparse(ua).query)["token"][0]
        with httpx.Client(timeout=30) as c:
            ok = c.get(ua)
            R.add("baseline signed URL for A", "PASS" if ok.status_code == 200 and ok.content == b"AAAA" else "FAIL", f"HTTP {ok.status_code}")

            head, payload, sig = token.split(".")
            bad_sig = ".".join([head, payload, ("A" if sig[0] != "A" else "B") + sig[1:]])
            r = c.get(replace_query(ua, token=bad_sig))
            R.add("corrupted JWT signature rejected", "PASS" if r.status_code >= 400 else "FAIL", f"HTTP {r.status_code}")

            r = c.get(replace_query(ua, token="not-a-jwt"))
            R.add("garbage token rejected", "PASS" if r.status_code >= 400 else "FAIL", f"HTTP {r.status_code}")

            ub_path = ua.replace(ka, kb)
            r = c.get(ub_path)
            R.add("token for A cannot read object B (path swapped)", "PASS" if (r.status_code >= 400 or r.content != b"BBBB") else "FAIL", f"HTTP {r.status_code}, returned B content={r.content == b'BBBB'}")

            no_token = ua.split("?")[0]
            r = c.get(no_token)
            R.add("same path without token rejected", "PASS" if r.status_code >= 400 else "FAIL", f"HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        R.add("tamper test", "FAIL", describe_exc(e))
    finally:
        try:
            fb.remove([ka, kb])
            R.add("cleanup", "PASS", "removed test objects")
        except Exception as e:  # noqa: BLE001
            R.add("cleanup", "FAIL", describe_exc(e))
    R.save()


if __name__ == "__main__":
    main()
