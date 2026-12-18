"""Supabase Storage adapter (supabase==2.34.0 / storage3==2.34.0), behaviour verified by the spike.

Spike facts relied on: upload to an existing key -> 409 (no overwrite); exists() False for missing;
download of missing -> 404; remove() of missing returns [] (safe retry); list() pages with limit/offset.
"""
from __future__ import annotations

from app.services.storage.base import StorageConflict, StorageNotFound, StoredObject, StorageUnavailable


def _status_of(exc: Exception) -> int | None:
    for attr in ("status", "status_code", "statusCode"):
        v = getattr(exc, attr, None)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    text = str(exc)
    for code in ("409", "404", "400", "403", "401", "413"):
        if f"'{code}'" in text or f'"{code}"' in text or f"statusCode': {code}" in text or f" {code} " in text:
            return int(code)
    if "Duplicate" in text or "already exists" in text:
        return 409
    if "not found" in text.lower():
        return 404
    return None


class SupabaseStorage:
    provider = "supabase"

    def __init__(self, url: str, secret_key: str, bucket: str, timeout: int = 30):
        from supabase import ClientOptions, create_client

        self.bucket = bucket
        self._client = create_client(url, secret_key, options=ClientOptions(storage_client_timeout=timeout))

    @property
    def _b(self):
        return self._client.storage.from_(self.bucket)

    def _wrap(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001 - map SDK/transport errors to our port's errors
            status = _status_of(e)
            if status == 409:
                raise StorageConflict(str(e)[:200]) from None
            if status == 404:
                raise StorageNotFound(str(e)[:200]) from None
            raise StorageUnavailable(type(e).__name__) from None

    def upload(self, key: str, data: bytes, content_type: str) -> None:
        self._wrap(self._b.upload, key, data, {"content-type": content_type, "upsert": "false"})

    def download(self, key: str) -> bytes:
        return self._wrap(self._b.download, key)

    def signed_url(self, key: str, ttl_seconds: int, download_name: str | None = None) -> str:
        opts = {"download": download_name} if download_name else None
        res = self._wrap(self._b.create_signed_url, key, ttl_seconds, opts) if opts else self._wrap(
            self._b.create_signed_url, key, ttl_seconds)
        url = res.get("signedURL") or res.get("signedUrl") or res.get("signed_url")
        if not url:
            raise StorageUnavailable("no signed url returned")
        return url

    def delete(self, key: str) -> None:
        self._wrap(self._b.remove, [key])

    def exists(self, key: str) -> bool:
        return bool(self._wrap(self._b.exists, key))

    def list_all(self, prefix: str) -> list[StoredObject]:
        out: list[StoredObject] = []
        stack = [prefix.rstrip("/")]
        while stack:
            folder = stack.pop()
            offset = 0
            while True:
                page = self._wrap(self._b.list, folder, {"limit": 1000, "offset": offset,
                                                        "sortBy": {"column": "name", "order": "asc"}})
                for it in page:
                    path = f"{folder}/{it['name']}" if folder else it["name"]
                    if it.get("id") is None:  # folder placeholder
                        stack.append(path)
                    else:
                        out.append(StoredObject(path, (it.get("metadata") or {}).get("size")))
                if len(page) < 1000:
                    break
                offset += 1000
        return out

    def ping(self) -> None:
        self._wrap(self._b.list, "", {"limit": 1})
