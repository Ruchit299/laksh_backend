"""Uniform error model: every error leaves the API as {code, message, details, request_id}."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

log = logging.getLogger("laksh.errors")

STATUS_BY_CODE: dict[str, int] = {
    # 400
    "VALIDATION_FAILED": 400, "INVALID_TIME_FORMAT": 400, "VALUE_OUT_OF_RANGE": 400, "BATCH_TOO_LARGE": 400,
    # 401
    "NOT_AUTHENTICATED": 401, "SESSION_EXPIRED": 401, "INVALID_CREDENTIALS": 401,
    # 403
    "FORBIDDEN": 403, "CSRF_FAILED": 403, "ORIGIN_REJECTED": 403, "OUT_OF_SCOPE": 403,
    "PASSWORD_CHANGE_REQUIRED": 403, "ACCOUNT_LOCKED": 403,
    # 404
    "NOT_FOUND": 404, "FILE_NOT_FOUND": 404,
    # 409
    "VERSION_CONFLICT": 409, "REVISION_CONFLICT": 409, "ROUND_LOCKED": 409, "ROUND_NOT_OPEN": 409,
    "DUPLICATE_PAPER_SCAN": 409, "DUPLICATE_PARTICIPANT": 409, "TIE_AT_CUTOFF": 409, "CALC_STALE": 409,
    "CONFIG_INCOMPLETE": 409, "INVALID_STATE": 409, "DUPLICATE": 409, "IN_USE": 409,
    # 413 / 415 / 422
    "FILE_TOO_LARGE": 413, "UNSUPPORTED_FILE_TYPE": 415,
    "FILE_CONTENT_INVALID": 422, "IMPORT_HAS_ERRORS": 422, "INCOMPATIBLE_PENALTY_UNIT": 422,
    "EXPRESSION_TYPE_ERROR": 422, "BUSINESS_RULE": 422,
    # 429 / 503 / 507
    "RATE_LIMITED": 429,
    "DOCUMENT_STORAGE_UNAVAILABLE": 503, "DATABASE_UNAVAILABLE": 503, "DATABASE_QUOTA_EXCEEDED": 503,
    "DOCUMENT_STORAGE_QUOTA_EXCEEDED": 507,
}


class AppError(Exception):
    def __init__(self, code: str, message: str = "", details: Any = None, status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message or code.replace("_", " ").capitalize()
        self.details = details
        self.status = status or STATUS_BY_CODE.get(code, 400)


def not_found(what: str = "Record") -> AppError:
    return AppError("NOT_FOUND", f"{what} not found")


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def error_body(code: str, message: str, details: Any, request: Request) -> dict:
    return {"code": code, "message": message, "details": details, "request_id": _rid(request)}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        return JSONResponse(error_body(exc.code, exc.message, exc.details, request), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        details = [
            {"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg"), "type": e.get("type")}
            for e in exc.errors()
        ]
        return JSONResponse(error_body("VALIDATION_FAILED", "Request validation failed", details, request), 400)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "VALIDATION_FAILED", 401: "NOT_AUTHENTICATED", 403: "FORBIDDEN"}.get(
            exc.status_code, "VALIDATION_FAILED"
        )
        return JSONResponse(error_body(code, str(exc.detail), None, request), exc.status_code)

    @app.exception_handler(OperationalError)
    async def _db_down(request: Request, exc: OperationalError):
        log.error("database operational error request_id=%s type=%s", _rid(request), type(exc.orig).__name__)
        text = str(exc.orig).lower()
        code = "DATABASE_QUOTA_EXCEEDED" if "quota" in text else "DATABASE_UNAVAILABLE"
        return JSONResponse(error_body(code, "Database unavailable, please retry", None, request), 503)

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception):
        log.exception("unhandled error request_id=%s", _rid(request))
        return JSONResponse(error_body("INTERNAL_ERROR", "Internal error", None, request), 500)
