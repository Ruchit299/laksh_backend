"""ASGI middleware: request body cap (413, from the spike) and security headers."""
from __future__ import annotations

from starlette.responses import JSONResponse

from app.core.config import get_settings


class BodyTooLarge(Exception):
    pass


def _too_large():
    return JSONResponse({"code": "FILE_TOO_LARGE", "message": "Upload is larger than allowed", "details": None,
                         "request_id": None}, status_code=413)


class BodyLimitMiddleware:
    """FastAPI turns any exception raised while reading the body into a generic 400; this swaps it for 413."""

    def __init__(self, app, max_body: int):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cl = dict(scope["headers"]).get(b"content-length")
        if cl is not None and cl.isdigit() and int(cl) > self.max_body:
            await _too_large()(scope, receive, send)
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
            nonlocal started
            if exceeded:
                if not started:
                    started = True
                    await _too_large()(scope, receive, send)
                return
            if m["type"] == "http.response.start":
                started = True
            await send(m)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not started:
                await _too_large()(scope, receive, send)


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app
        s = get_settings()
        img_src = "'self' blob: data:"
        if s.SUPABASE_URL:
            img_src += " " + s.SUPABASE_URL.rstrip("/")
        csp = (f"default-src 'self'; img-src {img_src}; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
               "script-src 'self'; worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'; "
               "base-uri 'self'; form-action 'self'")
        self.headers = [
            (b"content-security-policy", csp.encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"same-origin"),
            (b"permissions-policy", b"camera=(self), geolocation=(), microphone=()"),
            (b"x-frame-options", b"DENY"),
        ]
        if s.is_production:
            self.headers.append((b"strict-transport-security", b"max-age=31536000"))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_api = scope.get("path", "").startswith("/api")

        async def _send(m):
            if m["type"] == "http.response.start":
                hs = m.setdefault("headers", [])
                hs.extend(self.headers)
                if is_api and not any(k == b"cache-control" for k, _ in hs):
                    hs.append((b"cache-control", b"no-store"))
            await send(m)

        await self.app(scope, receive, _send)
