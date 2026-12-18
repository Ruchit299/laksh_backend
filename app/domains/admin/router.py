"""/api/admin: storage usage/health/reconcile and application settings."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.deps import require
from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.domains.files import service as fs
from app.models import AppSetting
from app.models.base import utcnow
from app.services.audit import audit

router = APIRouter(prefix="/admin", tags=["admin"])

# Known settings with validators. Unknown keys are rejected (no free-form config).
SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "leaderboard_refresh_seconds": {"type": int, "min": 5, "max": 300, "default": 15},
    "event_banner": {"type": str, "max_len": 200, "default": ""},
    "storage_warning_note": {"type": str, "max_len": 200, "default": ""},
    "kiosk_rotate_seconds": {"type": int, "min": 5, "max": 120, "default": 20},
    "support_contact": {"type": str, "max_len": 120, "default": ""},
}


class SettingsIn(BaseModel):
    values: dict[str, Any]


def read_settings(db: Session) -> dict[str, Any]:
    stored = {s.setting_key: s.value for s in db.scalars(select(AppSetting))}
    return {k: stored.get(k, spec["default"]) for k, spec in SETTINGS_SCHEMA.items()}


@router.get("/storage/usage")
def storage_usage(p: Principal = Depends(require("admin.storage")), db: Session = Depends(get_db)):
    return fs.usage_info(db)


@router.get("/storage/health")
def storage_health(p: Principal = Depends(require("admin.storage"))):
    s = get_settings()
    h = fs.storage_health(force=True)
    return {**h, "provider": s.STORAGE_PROVIDER, "bucket": s.SUPABASE_BUCKET,
            "last_error": fs.breaker.last_error}


@router.post("/storage/reconcile")
def storage_reconcile(p: Principal = Depends(require("admin.storage")), db: Session = Depends(get_db)):
    return fs.reconcile(db, p)


@router.get("/settings")
def get_app_settings(p: Principal = Depends(require("admin.settings")), db: Session = Depends(get_db)):
    return {"values": read_settings(db), "schema": {k: {kk: (vv.__name__ if isinstance(vv, type) else vv)
                                                         for kk, vv in v.items()} for k, v in SETTINGS_SCHEMA.items()}}


@router.put("/settings")
def put_app_settings(body: SettingsIn, p: Principal = Depends(require("admin.settings")),
                     db: Session = Depends(get_db)):
    before = read_settings(db)
    for k, v in body.values.items():
        spec = SETTINGS_SCHEMA.get(k)
        if spec is None:
            raise AppError("VALIDATION_FAILED", f"Unknown setting {k}")
        if spec["type"] is int:
            if not isinstance(v, int) or isinstance(v, bool) or not spec["min"] <= v <= spec["max"]:
                raise AppError("VALIDATION_FAILED", f"{k} must be an integer {spec['min']}-{spec['max']}")
        elif not isinstance(v, str) or len(v) > spec["max_len"]:
            raise AppError("VALIDATION_FAILED", f"{k} must be text up to {spec['max_len']} characters")
        row = db.get(AppSetting, k)
        if row is None:
            db.add(AppSetting(setting_key=k, value=v, updated_by=p.user_id))
        else:
            row.value, row.updated_by, row.updated_at = v, p.user_id, utcnow()
    db.flush()
    after = read_settings(db)
    audit(db, p.user_id, "UPDATE", "app_settings", None, before=before, after=after)
    db.commit()
    return {"values": after}


@router.get("/public-settings", dependencies=[])
def public_settings(db: Session = Depends(get_db), p: Principal = Depends(require("dashboard.read"))):
    v = read_settings(db)
    return {k: v[k] for k in ("leaderboard_refresh_seconds", "event_banner", "kiosk_rotate_seconds")}
