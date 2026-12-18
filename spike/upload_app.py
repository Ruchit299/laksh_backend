"""Spike FastAPI app: ASGI body-size guard + streamed hashing + concurrency limit.

Mirrors the planned upload handler without any storage or DB dependency.
"""
import asyncio
import hashlib

import psutil
from fastapi import FastAPI, File, Form, UploadFile
from starlette.responses import JSONResponse

MAX_BODY = 21 * 1024 * 1024  # 20 MB file + multipart overhead
LIMITS = {"EXCEL": 5 * 1024 * 1024, "PAPER_SCAN": 20 * 1024 * 1024}


class BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    def __init__(self, app, max_body: int):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cl = dict(scope["headers"]).get(b"content-length")
        if cl is not None and int(cl) > self.max_body:
            await JSONResponse({"code": "FILE_TOO_LARGE", "via": "content-length"}, status_code=413)(scope, receive, send)
            return
        received = 0
        started = False
        exceeded = False

        async def limited_receive():
            nonlocal received, exceeded
            m = await receive()
            if m["type"] == "http.request":
                received += len(m.get("body", b""))
                if received > self.max_body:
                    exceeded = True
                    raise BodyTooLarge()
            return m

        async def tracking_send(m):
            # FastAPI converts ANY exception raised while parsing the body into a
            # generic 400. When our limit was hit, replace whatever the app tries
            # to send with a proper 413.
            nonlocal started
            if exceeded:
                if not started:
                    started = True
                    await JSONResponse({"code": "FILE_TOO_LARGE", "via": "stream-count"}, status_code=413)(scope, receive, send)
                return
            if m["type"] == "http.response.start":
                started = True
            await send(m)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not started:
                started = True
                await JSONResponse({"code": "FILE_TOO_LARGE", "via": "stream-count"}, status_code=413)(scope, receive, send)


app = FastAPI()
app.add_middleware(BodyLimitMiddleware, max_body=MAX_BODY)
_sem = asyncio.Semaphore(2)


@app.post("/upload")
async def upload(kind: str = Form(...), file: UploadFile = File(...)):
    async with _sem:
        h = hashlib.sha256()
        n = 0
        while chunk := await file.read(1024 * 1024):
            n += len(chunk)
            h.update(chunk)
            if n > LIMITS[kind]:
                return JSONResponse({"code": "FILE_TOO_LARGE", "via": "handler"}, status_code=413)
        await file.seek(0)
        data = await file.read()  # the single in-memory copy the plan allows
        ok = len(data) == n
        del data
        return {"size": n, "sha256": h.hexdigest(), "copy_ok": ok}


@app.get("/mem")
def mem():
    p = psutil.Process()
    return {"rss_mb": p.memory_info().rss / 1048576}


@app.get("/health")
def health():
    return {"ok": True}
