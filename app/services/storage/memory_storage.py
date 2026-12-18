"""In-memory storage for tests and for local development without Supabase. Not for production."""
from __future__ import annotations

import time

from app.services.storage.base import StorageConflict, StorageNotFound, StoredObject, StorageUnavailable


class MemoryStorage:
    provider = "memory"

    def __init__(self, bucket: str = "memory-bucket"):
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.down = False  # tests flip this to simulate an outage

    def _check(self):
        if self.down:
            raise StorageUnavailable("simulated outage")

    def upload(self, key, data, content_type):
        self._check()
        if key in self.objects:
            raise StorageConflict(key)
        self.objects[key] = (bytes(data), content_type)

    def download(self, key):
        self._check()
        if key not in self.objects:
            raise StorageNotFound(key)
        return self.objects[key][0]

    def signed_url(self, key, ttl_seconds, download_name=None):
        self._check()
        if key not in self.objects:
            raise StorageNotFound(key)
        return f"memory://{self.bucket}/{key}?expires={int(time.time()) + ttl_seconds}"

    def delete(self, key):
        self._check()
        self.objects.pop(key, None)

    def exists(self, key):
        self._check()
        return key in self.objects

    def list_all(self, prefix):
        self._check()
        return [StoredObject(k, len(v[0])) for k, v in self.objects.items() if k.startswith(prefix)]

    def ping(self):
        self._check()
