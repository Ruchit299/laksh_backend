"""App factory: /api routers, middleware, health endpoints, and the built React PWA at /."""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from starlette.staticfiles import StaticFiles

from app.auth.router import router as auth_router
from app.core.config import get_settings
from app.core.context import RequestContextMiddleware
from app.core.db import SessionLocal
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import BodyLimitMiddleware, SecurityHeadersMiddleware
from app.domains.admin.router import router as admin_router
from app.domains.audit.router import router as audit_router
from app.domains.colleges.router import router as colleges_router
from app.domains.dashboard.router import router as dashboard_router
from app.domains.editions.router import router as editions_router
from app.domains.entry.router import router as entry_router
from app.domains.files.router import router as files_router
from app.domains.imports.router import router as imports_router
from app.domains.participants.router import router as participants_router
from app.domains.penalties.router import router as penalties_router
from app.domains.qualification.router import router as qualification_router
from app.domains.reports.router import router as reports_router
from app.domains.rounds.router import router as rounds_router
from app.domains.scoring.router import router as scoring_router
from app.domains.sessions.router import router as sessions_router
from app.domains.users.router import router as users_router

log = logging.getLogger("laksh")

DOMAIN_ROUTERS = [
    auth_router, users_router, editions_router, colleges_router, participants_router, rounds_router,
    penalties_router, sessions_router, entry_router, scoring_router, qualification_router, imports_router,
    reports_router, dashboard_router, files_router, admin_router, audit_router,
]


def health_router() -> APIRouter:
    r = APIRouter(tags=["health"])

    @r.get("/health")
    def health():
        return {"status": "ok"}

    @r.get("/health/ready")
    def ready():
        from app.domains.files.service import storage_health  # cached 60 s probe

        db_ok = True
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            db_ok = False
        st = storage_health()
        body = {"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "unavailable",
                "storage": st["status"]}
        return JSONResponse(body, status_code=200 if db_ok else 503)

    return r


def create_app() -> FastAPI:
    s = get_settings()
    setup_logging(s.LOG_LEVEL)
    app = FastAPI(
        title="Laksh Season-6 API",
        version="1.0.0",
        docs_url=None if s.is_production else "/api/docs",
        redoc_url=None,
        openapi_url=None if s.is_production else "/api/openapi.json",
    )
    install_error_handlers(app)
    api = APIRouter(prefix="/api")
    api.include_router(health_router())
    for r in DOMAIN_ROUTERS:
        api.include_router(r)
    app.include_router(api)

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    def api_404(rest: str):
        return JSONResponse({"code": "NOT_FOUND", "message": "Unknown API path", "details": None,
                             "request_id": None}, 404)

    static_dir = Path(s.STATIC_DIR)
    if (static_dir / "index.html").exists():
        assets = static_dir / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")
        index = static_dir / "index.html"

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            candidate = (static_dir / path).resolve()
            if path and candidate.is_file() and static_dir.resolve() in candidate.parents:
                headers = {"Cache-Control": "no-cache"} if path in ("sw.js", "manifest.webmanifest") else None
                return FileResponse(candidate, headers=headers)
            return FileResponse(index, headers={"Cache-Control": "no-cache"})

    # outermost first: context -> security headers -> body limit
    app.add_middleware(BodyLimitMiddleware, max_body=s.MAX_BODY_BYTES)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    log.info("app configured %s", s.safe_summary())
    return app


app = create_app()
