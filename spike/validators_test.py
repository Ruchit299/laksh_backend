"""Tests validators.py and measures openpyxl parsing cost for Excel size limits."""
import gc
import io
import os
import random
import time
import zipfile

import openpyxl
import psutil
from PIL import Image

import validators as V
from common import Results

R = Results("validators_test")


def expect_ok(name, fn, check=None):
    try:
        out = fn()
        ok = check(out) if check else True
        R.add(name, "PASS" if ok else "FAIL", f"accepted -> {out!r}"[:150])
    except V.Invalid as e:
        R.add(name, "FAIL", f"wrongly rejected: {e}")


def expect_reject(name, fn, code):
    try:
        fn()
        R.add(name, "FAIL", "accepted but should be rejected")
    except V.Invalid as e:
        R.add(name, "PASS" if e.code == code else "FAIL", f"rejected: {e}")


def img_bytes(fmt, size, noise=False, **kw):
    img = Image.new("RGB", size, (200, 180, 160))
    if noise:
        img = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    b = io.BytesIO()
    img.save(b, fmt, **kw)
    return b.getvalue()


def xlsx_rows(rows, cols=12):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in range(rows):
        ws.append([f"Player {r}", "COLLEGE"] + [round(random.uniform(7, 16), 2) for _ in range(cols - 2)])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def main():
    good = xlsx_rows(60)
    expect_ok("xlsx: realistic sheet (60 rows)", lambda: V.validate_xlsx(good))
    expect_reject("xlsx: plain text renamed .xlsx", lambda: V.validate_xlsx(b"hello world, not excel"), "FILE_CONTENT_INVALID")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<x/>")
        z.writestr("xl/workbook.xml", "<x/>")
        z.writestr("xl/vbaProject.bin", b"macro")
    expect_reject("xlsx: contains vbaProject.bin (macro)", lambda: V.validate_xlsx(buf.getvalue()), "FILE_CONTENT_INVALID")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<x/>")
        with z.open("xl/workbook.xml", "w", force_zip64=True) as f:
            for _ in range(150):
                f.write(b"0" * (1024 * 1024))
    R.add("zip bomb sample size", "INFO", f"{len(buf.getvalue()) / 1024:.0f} KB compressed -> 150 MB declared")
    expect_reject("xlsx: zip bomb (150 MB uncompressed, tiny file)", lambda: V.validate_xlsx(buf.getvalue()), "FILE_CONTENT_INVALID")

    expect_ok("jpeg (2000x1500 noise)", lambda: V.validate_image(img_bytes("JPEG", (2000, 1500), noise=True, quality=75)), lambda k: k == "jpg")
    expect_ok("png", lambda: V.validate_image(img_bytes("PNG", (800, 600))), lambda k: k == "png")
    expect_ok("webp", lambda: V.validate_image(img_bytes("WEBP", (800, 600))), lambda k: k == "webp")
    expect_reject("text file renamed .jpg", lambda: V.validate_image(b"just some text pretending to be a photo"), "FILE_CONTENT_INVALID")
    expect_reject("HEIC header", lambda: V.validate_image(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64), "UNSUPPORTED_FILE_TYPE")

    jpg = img_bytes("JPEG", (2000, 1500), noise=True, quality=75)
    expect_reject("truncated JPEG (cut at 60%)", lambda: V.validate_image(jpg[: int(len(jpg) * 0.6)]), "FILE_CONTENT_INVALID")

    p = psutil.Process()
    gc.collect()
    base = p.memory_info().rss
    t = time.perf_counter()
    big = img_bytes("JPEG", (9000, 6000), quality=50)  # 54 MP flat colour -> tiny file
    R.add("decompression-bomb sample", "INFO", f"9000x6000 (54 MP) JPEG is only {len(big) / 1024:.0f} KB")
    t = time.perf_counter()
    expect_reject("jpeg 54 MP rejected on header size", lambda: V.validate_image(big), "FILE_CONTENT_INVALID")
    gc.collect()
    R.add("rejection cost", "INFO", f"{(time.perf_counter() - t) * 1000:.0f} ms, RSS growth {(p.memory_info().rss - base) / 1048576:.0f} MB")

    # ---- openpyxl memory vs file size ---------------------------------------
    for rows in (60, 20000, 60000):
        data = xlsx_rows(rows)
        mb = len(data) / 1048576
        for read_only in (True, False):
            gc.collect()
            b0 = p.memory_info().rss
            peak = b0
            t = time.perf_counter()
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=read_only, data_only=True)
            n = 0
            for row in wb.active.iter_rows(values_only=True):
                n += 1
                if n % 2000 == 0:
                    peak = max(peak, p.memory_info().rss)
            peak = max(peak, p.memory_info().rss)
            wb.close()
            R.add(f"openpyxl {rows} rows ({mb:.2f} MB file) read_only={read_only}", "INFO", f"{time.perf_counter() - t:.1f}s, RSS growth ~{(peak - b0) / 1048576:.0f} MB")
        del data
    R.save()


if __name__ == "__main__":
    main()
