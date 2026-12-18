"""Per-request context (request id, client ip) available to audit writers and logs."""
from __future__ import annotations

import uuid
from contextvars import ContextVar

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
client_ip_var: ContextVar[str | None] = ContextVar("client_ip", default=None)


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = rid
        t1 = request_id_var.set(rid)
        client = scope.get("client")
        t2 = client_ip_var.set(client[0] if client else None)

        async def _send(m):
            if m["type"] == "http.response.start":
                m.setdefault("headers", []).append((b"x-request-id", rid.encode()))
            await send(m)

        try:
            await self.app(scope, receive, _send)
        finally:
            request_id_var.reset(t1)
            client_ip_var.reset(t2)
