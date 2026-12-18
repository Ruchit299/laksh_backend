"""Phase 0 spike: Supabase Storage via supabase==2.34.0.

Uses ONLY a dedicated spike bucket (SUPABASE_BUCKET, default project-documents-spike)
under a random prefix, and removes everything it uploads at the end.
Secrets are read from the environment and never printed.
"""
import gc
import hashlib
import io
import os
import threading
import time
import uuid
from urllib.parse import urlparse

import httpx
import openpyxl
import psutil

from supabase import ClientOptions, create_client

from common import TMP_DIR, Results, describe_exc, env

R = Results("storage_spike")
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class PeakRSS:
    """Samples this process' RSS every 10 ms; reports growth over the baseline."""

    def __enter__(self):
        gc.collect()
        self.p = psutil.Process()
        self.base = self.p.memory_info().rss
        self.peak = self.base
        self._stop = False
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        return self

    def _run(self):
        while not self._stop:
            self.peak = max(self.peak, self.p.memory_info().rss)
            time.sleep(0.01)

    def __exit__(self, *a):
        self._stop = True
        self.t.join()
        self.peak = max(self.peak, self.p.memory_info().rss)

    @property
    def delta_mb(self):
        return (self.peak - self.base) / 1048576


def make_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["SR", "Name", "60 Mt"])
    ws.append([1, "Test Player", 7.37])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def key_for(prefix: str, folder: str, ext: str) -> str:
    return f"{prefix}/editions/1/rounds/2/sessions/3/{folder}/{uuid.uuid4()}.{ext}"


def main():
    url = env("SUPABASE_URL").rstrip("/")
    secret = env("SUPABASE_SECRET_KEY")
    pub = env("SUPABASE_PUBLISHABLE_KEY")
    bucket = env("SUPABASE_BUCKET", "project-documents-spike")
    if not url or not secret:
        R.add("env", "BLOCKED", "SUPABASE_URL or SUPABASE_SECRET_KEY not set")
        R.save()
        return
    host = urlparse(url).netloc
    prefix = f"spike-{uuid.uuid4().hex[:12]}"
    uploaded = []  # keys to clean up

    # ---- T1: client with sb_secret_ key -------------------------------------
    try:
        sb = create_client(url, secret, options=ClientOptions(storage_client_timeout=30))
        R.add("T1 create_client with sb_secret_ key", "PASS", "client created (no format rejection by SDK)")
    except Exception as e:  # noqa: BLE001
        R.add("T1 create_client with sb_secret_ key", "FAIL", describe_exc(e))
        R.save()
        return

    # ---- T2: bucket exists / private ----------------------------------------
    try:
        try:
            b = sb.storage.get_bucket(bucket)
            R.add("T2a spike bucket exists", "INFO", "already existed")
        except Exception as e:  # noqa: BLE001
            R.add("T2a get_bucket on missing bucket", "INFO", describe_exc(e))
            sb.storage.create_bucket(bucket, options={"public": False})
            b = sb.storage.get_bucket(bucket)
            R.add("T2b create_bucket (private)", "PASS", "created")
        is_public = getattr(b, "public", None)
        R.add("T2c bucket is private", "PASS" if is_public is False else "FAIL", f"public={is_public}")
    except Exception as e:  # noqa: BLE001
        R.add("T2 bucket setup", "FAIL", describe_exc(e))
        R.save()
        return

    fb = sb.storage.from_(bucket)

    # ---- T3: small upload, content type, no overwrite ------------------------
    xlsx = make_xlsx_bytes()
    k_small = key_for(prefix, "excel", "xlsx")
    lat = []
    try:
        s = time.perf_counter()
        resp = fb.upload(k_small, xlsx, {"content-type": XLSX_MIME})
        lat.append((time.perf_counter() - s) * 1000)
        uploaded.append(k_small)
        R.add("T3a upload bytes (lowercase content-type)", "PASS", f"{lat[0]:.0f} ms")
        rp = getattr(resp, "path", None) or getattr(resp, "full_path", None)
        R.add("T3b returned path equals requested key", "PASS" if rp == k_small else "INFO", f"returned={'same' if rp == k_small else rp!r}")
        info = fb.info(k_small)
        ctype = info.get("content_type") or info.get("contentType") or info.get("mimetype")
        size = info.get("size")
        R.add("T3c stored content-type / size", "PASS" if (ctype == XLSX_MIME and size == len(xlsx)) else "FAIL", f"content_type={ctype} size={size} expected_size={len(xlsx)}", info_keys=sorted(info.keys()))
    except Exception as e:  # noqa: BLE001
        R.add("T3 small upload", "FAIL", describe_exc(e))

    k_case = key_for(prefix, "attachments", "xlsx")
    try:
        fb.upload(k_case, xlsx, {"Content-Type": XLSX_MIME})
        uploaded.append(k_case)
        info = fb.info(k_case)
        ctype = info.get("content_type") or info.get("contentType") or info.get("mimetype")
        R.add("T3d upload with capitalised 'Content-Type' option", "PASS" if ctype == XLSX_MIME else "INFO", f"stored content_type={ctype}  (tests SDK header-casing issues)")
    except Exception as e:  # noqa: BLE001
        R.add("T3d capitalised Content-Type option", "FAIL", describe_exc(e))

    # ---- T4: overwrite refused ---------------------------------------------
    try:
        fb.upload(k_small, xlsx, {"content-type": XLSX_MIME})
        R.add("T4 second upload to same key refused", "FAIL", "overwrote silently")
    except Exception as e:  # noqa: BLE001
        R.add("T4 second upload to same key refused", "PASS", describe_exc(e))

    # ---- T5: BytesIO input ---------------------------------------------------
    k_bio = key_for(prefix, "attachments", "bin")
    try:
        fb.upload(k_bio, io.BytesIO(b"hello"), {"content-type": "application/octet-stream"})
        uploaded.append(k_bio)
        R.add("T5 BytesIO accepted by upload()", "INFO", "accepted (differs from source reading)")
    except Exception as e:  # noqa: BLE001
        R.add("T5 BytesIO accepted by upload()", "INFO", "rejected as expected: " + describe_exc(e))

    # ---- T6: exists / download ----------------------------------------------
    try:
        s = time.perf_counter()
        present = fb.exists(k_small)
        t_ex = (time.perf_counter() - s) * 1000
        R.add("T6a exists(present)", "PASS" if present is True else "FAIL", f"{present} ({t_ex:.0f} ms)")
    except Exception as e:  # noqa: BLE001
        R.add("T6a exists(present)", "FAIL", describe_exc(e))
    try:
        missing = fb.exists(f"{prefix}/does/not/exist.bin")
        R.add("T6b exists(missing)", "PASS" if missing is False else "FAIL", f"{missing}")
    except Exception as e:  # noqa: BLE001
        R.add("T6b exists(missing)", "FAIL", "raised: " + describe_exc(e))
    try:
        data = fb.download(k_small)
        same = hashlib.sha256(data).hexdigest() == hashlib.sha256(xlsx).hexdigest()
        R.add("T6c download returns identical bytes", "PASS" if same else "FAIL", f"{len(data)} bytes")
    except Exception as e:  # noqa: BLE001
        R.add("T6c download", "FAIL", describe_exc(e))
    try:
        fb.download(f"{prefix}/does/not/exist.bin")
        R.add("T6d download(missing)", "FAIL", "no error")
    except Exception as e:  # noqa: BLE001
        R.add("T6d download(missing) raises", "PASS", describe_exc(e))

    # ---- T7: signed URLs ----------------------------------------------------
    try:
        s = time.perf_counter()
        su = fb.create_signed_url(k_small, 300, {"download": "Round 1 - Sheet.xlsx"})
        t_su = (time.perf_counter() - s) * 1000
        signed = su.get("signedUrl") or su.get("signedURL")
        https_ok = isinstance(signed, str) and signed.startswith("https://") and urlparse(signed).netloc == host
        R.add("T7a signed URL (300 s) returned", "PASS" if https_ok else "FAIL", f"https+same host={https_ok}, keys={sorted(su.keys())}, {t_su:.0f} ms (URL itself not printed)")
        with httpx.Client(timeout=30) as c:
            r = c.get(signed)
            cd = r.headers.get("content-disposition", "")
            R.add("T7b signed URL fetch (no auth header)", "PASS" if r.status_code == 200 and r.content == xlsx else "FAIL", f"HTTP {r.status_code}, bytes match={r.content == xlsx}")
            R.add("T7c download filename honoured", "PASS" if "Round 1" in cd or "Round%201" in cd else "INFO", f"content-disposition={cd[:120]!r}")
            tampered = signed[:-3] + ("aaa" if not signed.endswith("aaa") else "bbb")
            r2 = c.get(tampered)
            R.add("T7d tampered token rejected", "PASS" if r2.status_code >= 400 else "FAIL", f"HTTP {r2.status_code}")
            su2 = fb.create_signed_url(k_small, 2)
            u2 = su2.get("signedUrl") or su2.get("signedURL")
            ok_now = c.get(u2).status_code
            time.sleep(4.5)
            late = c.get(u2).status_code
            R.add("T7e URL expires (2 s TTL, fetched after 4.5 s)", "PASS" if ok_now == 200 and late >= 400 else "FAIL", f"before={ok_now} after={late}")
            if pub:
                ra = c.get(f"{url}/storage/v1/object/public/{bucket}/{k_small}")
                R.add("T7f anonymous /public/ URL on private bucket", "PASS" if ra.status_code >= 400 else "FAIL", f"HTTP {ra.status_code}")
                rb = c.get(f"{url}/storage/v1/object/authenticated/{bucket}/{k_small}", headers={"apikey": pub})
                R.add("T7g publishable key cannot read object", "PASS" if rb.status_code >= 400 else "FAIL", f"HTTP {rb.status_code}")
    except Exception as e:  # noqa: BLE001
        R.add("T7 signed URLs", "FAIL", describe_exc(e))

    # ---- T8: larger uploads + memory ---------------------------------------
    for label, nbytes in (("5 MB", 5 * 1048576), ("20 MB", 20 * 1048576)):
        payload = os.urandom(nbytes)
        sha = hashlib.sha256(payload).hexdigest()
        # (a) bytes
        k = key_for(prefix, "paper-scans", "jpg")
        try:
            with PeakRSS() as m:
                s = time.perf_counter()
                fb.upload(k, payload, {"content-type": "image/jpeg"})
                dt = time.perf_counter() - s
            uploaded.append(k)
            R.add(f"T8 upload {label} as bytes", "PASS", f"{dt:.1f}s, RSS growth during call {m.delta_mb:.0f} MB (payload {nbytes/1048576:.0f} MB already in memory)")
        except Exception as e:  # noqa: BLE001
            R.add(f"T8 upload {label} as bytes", "FAIL", describe_exc(e))
            continue
        # (b) from a file path
        p = TMP_DIR / f"payload_{nbytes}.bin"
        p.write_bytes(payload)
        k2 = key_for(prefix, "paper-scans", "jpg")
        try:
            with PeakRSS() as m:
                s = time.perf_counter()
                fb.upload(k2, p, {"content-type": "image/jpeg"})
                dt = time.perf_counter() - s
            uploaded.append(k2)
            R.add(f"T8 upload {label} from Path", "PASS", f"{dt:.1f}s, RSS growth {m.delta_mb:.0f} MB")
        except Exception as e:  # noqa: BLE001
            R.add(f"T8 upload {label} from Path", "FAIL", describe_exc(e))
        # (c) from an open BufferedReader
        k3 = key_for(prefix, "paper-scans", "jpg")
        try:
            with open(p, "rb") as fh, PeakRSS() as m:
                s = time.perf_counter()
                fb.upload(k3, fh, {"content-type": "image/jpeg"})
                dt = time.perf_counter() - s
            uploaded.append(k3)
            R.add(f"T8 upload {label} from BufferedReader", "PASS", f"{dt:.1f}s, RSS growth {m.delta_mb:.0f} MB")
        except Exception as e:  # noqa: BLE001
            R.add(f"T8 upload {label} from BufferedReader", "FAIL", describe_exc(e))
        # (d) download integrity + memory
        try:
            with PeakRSS() as m:
                s = time.perf_counter()
                back = fb.download(k)
                dt = time.perf_counter() - s
            R.add(f"T8 download {label}", "PASS" if hashlib.sha256(back).hexdigest() == sha else "FAIL", f"{dt:.1f}s, RSS growth {m.delta_mb:.0f} MB, integrity ok={hashlib.sha256(back).hexdigest() == sha}")
            del back
        except Exception as e:  # noqa: BLE001
            R.add(f"T8 download {label}", "FAIL", describe_exc(e))
        p.unlink(missing_ok=True)
        del payload

    # ---- T9: list pagination, folders, metadata ----------------------------
    folder = f"{prefix}/editions/1/rounds/2/sessions/3/excel"
    try:
        for _ in range(4):
            kk = key_for(prefix, "excel", "xlsx")
            fb.upload(kk, b"x", {"content-type": "application/octet-stream"})
            uploaded.append(kk)
        page1 = fb.list(folder, {"limit": 2, "offset": 0, "sortBy": {"column": "name", "order": "asc"}})
        page2 = fb.list(folder, {"limit": 2, "offset": 2, "sortBy": {"column": "name", "order": "asc"}})
        page3 = fb.list(folder, {"limit": 2, "offset": 4, "sortBy": {"column": "name", "order": "asc"}})
        names = [x["name"] for x in page1 + page2 + page3]
        R.add("T9a list pagination (limit/offset)", "PASS" if len(page1) == 2 and len(page2) == 2 and len(set(names)) == len(names) else "FAIL", f"pages={len(page1)}/{len(page2)}/{len(page3)}, total unique={len(set(names))}")
        item = page1[0]
        meta = item.get("metadata") or {}
        R.add("T9b list items carry size metadata", "PASS" if "size" in meta else "FAIL", f"item keys={sorted(item.keys())}, metadata keys={sorted(meta.keys())}")
        root = fb.list(prefix)
        folders = [x for x in root if x.get("id") is None]
        R.add("T9c folders appear as entries without id", "PASS" if folders else "INFO", f"root entries={len(root)}, folder-like={len(folders)}")
    except Exception as e:  # noqa: BLE001
        R.add("T9 list", "FAIL", describe_exc(e))

    # ---- T10: remove ---------------------------------------------------------
    try:
        k_rm = key_for(prefix, "attachments", "txt")
        fb.upload(k_rm, b"to delete", {"content-type": "text/plain"})
        out = fb.remove([k_rm])
        R.add("T10a remove existing returns list", "PASS" if len(out) == 1 else "INFO", f"returned {len(out)} item(s)")
        R.add("T10b exists after remove", "PASS" if fb.exists(k_rm) is False else "FAIL", "gone")
        out2 = fb.remove([k_rm])
        R.add("T10c remove already-missing (idempotent?)", "INFO", f"returned {len(out2)} item(s), no exception -> safe to retry purge")
    except Exception as e:  # noqa: BLE001
        R.add("T10 remove", "FAIL", describe_exc(e))

    # ---- T11: failure classification ---------------------------------------
    def attempt(label, make_client, bucket_name=bucket, size=64):
        try:
            c = make_client()
            c.storage.from_(bucket_name).upload(f"{prefix}/fail/{uuid.uuid4()}.bin", os.urandom(size), {"content-type": "application/octet-stream"})
            R.add(label, "INFO", "no error (unexpected)")
        except Exception as e:  # noqa: BLE001
            R.add(label, "INFO", describe_exc(e), exc_class=type(e).__name__)

    attempt("T11a unreachable host", lambda: create_client("https://nonexistent-spike-xyz123.supabase.co", secret, options=ClientOptions(storage_client_timeout=8)))
    attempt("T11b invalid secret key", lambda: create_client(url, "sb_secret_" + "x" * 31, options=ClientOptions(storage_client_timeout=10)))
    attempt("T11c missing bucket", lambda: sb, bucket_name="no-such-bucket-spike")
    attempt("T11d client timeout (0.01 s)", lambda: create_client(url, secret, options=ClientOptions(storage_client_timeout=0.01)), size=1048576)

    # ---- T12: latency summary ----------------------------------------------
    try:
        lat = []
        for _ in range(5):
            s = time.perf_counter()
            fb.exists(k_small)
            lat.append((time.perf_counter() - s) * 1000)
        R.add("T12 exists() latency", "INFO", f"min {min(lat):.0f} / avg {sum(lat)/len(lat):.0f} / max {max(lat):.0f} ms (from this machine, not Render)")
    except Exception as e:  # noqa: BLE001
        R.add("T12 latency", "FAIL", describe_exc(e))

    # ---- cleanup ------------------------------------------------------------
    try:
        for i in range(0, len(uploaded), 100):
            fb.remove(uploaded[i : i + 100])
        leftovers = []
        stack = [prefix]
        while stack:
            cur = stack.pop()
            for it in fb.list(cur, {"limit": 1000}):
                if it.get("id") is None:
                    stack.append(f"{cur}/{it['name']}")
                else:
                    leftovers.append(f"{cur}/{it['name']}")
        if leftovers:
            fb.remove(leftovers)
        R.add("cleanup", "PASS", f"removed {len(uploaded)} tracked + {len(leftovers)} leftover object(s)")
    except Exception as e:  # noqa: BLE001
        R.add("cleanup", "FAIL", describe_exc(e) + " -- manual cleanup of prefix may be needed: " + prefix)

    R.save()


if __name__ == "__main__":
    main()
