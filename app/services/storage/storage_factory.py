"""Storage factory + circuit breaker (3 consecutive failures -> fail fast for 60 s)."""
from __future__ import annotations

import threading
import time

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.storage.base import StorageBackend, StorageConflict, StorageNotFound, StorageUnavailable

_backend: StorageBackend | None = None
_lock = threading.Lock()
FAIL_THRESHOLD = 3
OPEN_SECONDS = 60


class Breaker:
    def __init__(self):
        self.failures = 0
        self.open_until = 0.0
        self.last_error: str | None = None
        self.last_ok: float | None = None

    def call(self, fn, *a, **kw):
        if time.monotonic() < self.open_until:
            raise AppError("DOCUMENT_STORAGE_UNAVAILABLE", "Document storage unavailable (circuit open)")
        try:
            out = fn(*a, **kw)
        except StorageUnavailable as e:
            self.failures += 1
            self.last_error = str(e)
            if self.failures >= FAIL_THRESHOLD:
                self.open_until = time.monotonic() + OPEN_SECONDS
            raise AppError("DOCUMENT_STORAGE_UNAVAILABLE", "Document storage unavailable") from None
        except (StorageNotFound, StorageConflict):
            self.failures = 0
            raise
        self.failures = 0
        self.last_ok = time.time()
        return out

    def reset(self):
        self.__init__()

    @property
    def state(self) -> str:
        return "OPEN" if time.monotonic() < self.open_until else "CLOSED"


breaker = Breaker()


def get_storage() -> StorageBackend:
    global _backend
    with _lock:
        if _backend is None:
            s = get_settings()
            if s.STORAGE_PROVIDER == "memory":
                from app.services.storage.memory_storage import MemoryStorage

                _backend = MemoryStorage(s.SUPABASE_BUCKET)
            else:
                from app.services.storage.supabase_storage import SupabaseStorage

                if not s.SUPABASE_URL or not s.SUPABASE_SECRET_KEY.get_secret_value():
                    raise AppError("DOCUMENT_STORAGE_UNAVAILABLE", "Storage is not configured")
                try:
                    _backend = SupabaseStorage(s.SUPABASE_URL, s.SUPABASE_SECRET_KEY.get_secret_value(),
                                               s.SUPABASE_BUCKET)
                except Exception:  # noqa: BLE001
                    raise AppError("DOCUMENT_STORAGE_UNAVAILABLE", "Storage client could not be created") from None
        return _backend


def set_storage(backend: StorageBackend | None) -> None:
    """Tests inject a MemoryStorage here."""
    global _backend
    with _lock:
        _backend = backend
    breaker.reset()


def storage_call(method: str, *a, **kw):
    backend = get_storage()
    return breaker.call(getattr(backend, method), *a, **kw)
