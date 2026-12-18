"""Storage port. Business code never sees Supabase types; only these methods and errors."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class StorageUnavailable(Exception):
    """Network/service failure -> 503 DOCUMENT_STORAGE_UNAVAILABLE."""


class StorageNotFound(Exception):
    pass


class StorageConflict(Exception):
    """Key already exists (uploads never overwrite)."""


@dataclass
class StoredObject:
    key: str
    size: int | None


class StorageBackend(Protocol):
    provider: str
    bucket: str

    def upload(self, key: str, data: bytes, content_type: str) -> None: ...
    def download(self, key: str) -> bytes: ...
    def signed_url(self, key: str, ttl_seconds: int, download_name: str | None = None) -> str: ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...
    def list_all(self, prefix: str) -> list[StoredObject]: ...
    def ping(self) -> None: ...
