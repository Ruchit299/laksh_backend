"""Runs upload_app under uvicorn and measures server RSS during upload scenarios."""
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import psutil

from common import TMP_DIR, Results

R = Results("upload_memory_test")
HERE = Path(__file__).resolve().parent
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
MB = 1024 * 1024


def total_rss(pid) -> float:
    """RSS (MB) of the launched process plus all descendants.

    On Windows the venv python.exe is a launcher stub that spawns the real
    interpreter as a child, so the stub alone would read ~3 MB.
    """
    try:
        p = psutil.Process(pid)
        procs = [p] + p.children(recursive=True)
        return sum(x.memory_info().rss for x in procs) / MB
    except psutil.Error:
        return 0.0


class ServerPeak:
    def __init__(self, pid):
        self.pid = pid
        self.stop = False
        self.peak = 0.0
        self.t = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop:
            self.peak = max(self.peak, total_rss(self.pid))
            time.sleep(0.01)

    def __enter__(self):
        self.peak = total_rss(self.pid)
        self.t.start()
        return self

    def __exit__(self, *a):
        self.stop = True
        self.t.join()


def make_file(name, size):
    p = TMP_DIR / name
    h = hashlib.sha256()
    with open(p, "wb") as f:
        left = size
        while left:
            b = os.urandom(min(MB, left))
            f.write(b)
            h.update(b)
            left -= len(b)
    return p, h.hexdigest()


def upload(path, kind, timeout=120):
    with open(path, "rb") as fh:
        return httpx.post(f"{BASE}/upload", data={"kind": kind}, files={"file": (path.name, fh, "image/jpeg")}, timeout=timeout)


def main():
    env = dict(os.environ)
    proc = subprocess.Popen([sys.executable, "-I", "-m", "uvicorn", "upload_app:app", "--port", str(PORT), "--log-level", "warning"], cwd=str(HERE), env={**env, "PYTHONPATH": str(HERE)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                if httpx.get(f"{BASE}/health", timeout=1).status_code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        time.sleep(1.0)  # let the server settle after startup
        base = total_rss(proc.pid)
        R.add("server baseline RSS", "INFO", f"{base:.0f} MB (Python {sys.version.split()[0]}, Windows, not Render)")

        f5, h5 = make_file("e5.bin", 5 * MB)
        f20, h20 = make_file("s20.bin", 20 * MB)
        f6, _ = make_file("e6.bin", 6 * MB)
        f25, _ = make_file("s25.bin", 25 * MB)

        with ServerPeak(proc.pid) as sp:
            r = upload(f5, "EXCEL")
        R.add("5 MB EXCEL accepted", "PASS" if r.status_code == 200 and r.json().get("sha256") == h5 else "FAIL", f"HTTP {r.status_code}, server peak {sp.peak:.0f} MB (+{sp.peak - base:.0f})")

        with ServerPeak(proc.pid) as sp:
            r = upload(f20, "PAPER_SCAN")
        R.add("20 MB PAPER_SCAN accepted", "PASS" if r.status_code == 200 and r.json().get("sha256") == h20 else "FAIL", f"HTTP {r.status_code}, server peak {sp.peak:.0f} MB (+{sp.peak - base:.0f})")

        with ServerPeak(proc.pid) as sp:
            r = upload(f6, "EXCEL")
        R.add("6 MB as EXCEL rejected by per-kind limit", "PASS" if r.status_code == 413 else "FAIL", f"HTTP {r.status_code} via={r.json().get('via')}, server peak {sp.peak:.0f} MB (+{sp.peak - base:.0f}) - body already received in full")

        t = time.perf_counter()
        with ServerPeak(proc.pid) as sp:
            try:
                r = upload(f25, "PAPER_SCAN")
                code, via = r.status_code, r.json().get("via")
            except Exception as e:  # noqa: BLE001
                code, via = type(e).__name__, "connection aborted"
        R.add("25 MB rejected by Content-Length guard", "PASS" if code in (413, "WriteError", "ConnectError", "RemoteProtocolError", "WriteTimeout") else "FAIL", f"result={code} via={via}, {time.perf_counter() - t:.1f}s, server peak +{sp.peak - base:.0f} MB")

        def gen():
            boundary_head = b'--B\r\nContent-Disposition: form-data; name="kind"\r\n\r\nPAPER_SCAN\r\n--B\r\nContent-Disposition: form-data; name="file"; filename="x.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'
            yield boundary_head
            for _ in range(40):
                yield os.urandom(MB)
            yield b"\r\n--B--\r\n"

        t = time.perf_counter()
        with ServerPeak(proc.pid) as sp:
            try:
                r = httpx.post(f"{BASE}/upload", content=gen(), headers={"Content-Type": "multipart/form-data; boundary=B"}, timeout=60)
                code, via = r.status_code, (r.json().get("via") if r.headers.get("content-type", "").startswith("application/json") else "?")
            except Exception as e:  # noqa: BLE001
                code, via = type(e).__name__, "connection aborted"
        R.add("40 MB chunked body (no Content-Length) cut off", "PASS" if code in (413, "WriteError", "RemoteProtocolError", "WriteTimeout", "ReadError") else "FAIL", f"result={code} via={via}, {time.perf_counter() - t:.1f}s, server peak +{sp.peak - base:.0f} MB")

        results = []

        def worker():
            results.append(upload(f20, "PAPER_SCAN").status_code)

        with ServerPeak(proc.pid) as sp:
            ts = [threading.Thread(target=worker) for _ in range(3)]
            [x.start() for x in ts]
            [x.join() for x in ts]
        R.add("3 concurrent 20 MB uploads (semaphore=2)", "PASS" if results == [200, 200, 200] else "FAIL", f"statuses={results}, server peak {sp.peak:.0f} MB (+{sp.peak - base:.0f})")

        after = httpx.get(f"{BASE}/mem", timeout=5).json()["rss_mb"]
        R.add("server RSS after all scenarios", "INFO", f"{after:.0f} MB (baseline {base:.0f})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        for p in TMP_DIR.glob("*.bin"):
            p.unlink(missing_ok=True)
    R.save()


if __name__ == "__main__":
    main()
