"""Where uploaded files live: Supabase Storage, in two buckets.

* PUBLIC (`media`): photos, videos and brochures customers are sent. It must be public, because WhatsApp's servers fetch the file
  by URL. Random names make the URLs unguessable and mean two uploads never overwrite each other.
* PRIVATE (`media-private`): team-only documents — title deeds, survey plans, IDs (audit HZ-023). Never public, never sent to a
  customer, never given to the assistant. A team member opens one through a link signed for a few minutes, and the portal records who.

The database keeps only the public URL string (or, for a private file, its path); the bytes live here, one folder per tenant:
`<tenant_id>/<random>.<ext>`.
"""
from __future__ import annotations
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx


class MediaStorageError(RuntimeError):
    pass


class SupabaseMediaStorage:
    def __init__(self, supabase_url: str, service_key: str, bucket: str = "media", max_video_mb: int = 16, transport=None):
        self.base = supabase_url.rstrip("/")
        self.bucket = bucket
        self.private_bucket = f"{bucket}-private"
        self.max_mb = max_video_mb
        self._headers = {"apikey": service_key}
        if service_key.startswith("eyJ"):                       # legacy JWT-style keys also go in Authorization; new sb_secret_ keys must not
            self._headers["Authorization"] = f"Bearer {service_key}"
        self._transport = transport
        self._ready: set[str] = set()

    def public_url(self, path: str) -> str:
        return f"{self.base}/storage/v1/object/public/{self.bucket}/{path}"

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=60.0, headers=self._headers, transport=self._transport)

    def _bucket(self, private: bool) -> str:
        return self.private_bucket if private else self.bucket

    async def _ensure_bucket(self, private: bool = False) -> None:
        bucket = self._bucket(private)
        if bucket in self._ready:
            return
        async with self._client() as c:
            r = await c.post(f"{self.base}/storage/v1/bucket", json={"id": bucket, "name": bucket, "public": not private,
                                                                        "file_size_limit": self.max_mb * 1024 * 1024 + 1024})
        if r.status_code >= 400 and "exist" not in r.text.lower() and r.status_code != 409:
            raise MediaStorageError(f"Could not create the storage bucket ({r.status_code}): {r.text[:160]}")
        if private:
            # An existing bucket of that name created public by hand would defeat the point: make sure it is private.
            async with self._client() as c:
                u = await c.put(f"{self.base}/storage/v1/bucket/{bucket}", json={"id": bucket, "name": bucket, "public": False})
            if u.status_code >= 400:
                raise MediaStorageError(f"Could not make the private bucket private ({u.status_code}): {u.text[:160]}")
        self._ready.add(bucket)

    async def put(self, path: str, data: bytes, content_type: str, *, private: bool = False) -> str:
        """Store the file. Returns its public URL, or for a private file its path (there is no URL until one is signed)."""
        await self._ensure_bucket(private)
        async with self._client() as c:
            r = await c.post(f"{self.base}/storage/v1/object/{self._bucket(private)}/{path}", content=data,
                             headers={"content-type": content_type, "x-upsert": "false",
                                      "cache-control": "private, max-age=0" if private else "max-age=31536000"})
        if r.status_code >= 400:
            raise MediaStorageError(f"Storage rejected the upload ({r.status_code}): {r.text[:160]}")
        return path if private else self.public_url(path)

    async def signed_url(self, path: str, seconds: int = 600) -> str:
        """A link to a PRIVATE file that stops working after `seconds`."""
        async with self._client() as c:
            r = await c.post(f"{self.base}/storage/v1/object/sign/{self.private_bucket}/{path}", json={"expiresIn": int(seconds)})
        if r.status_code >= 400:
            raise MediaStorageError(f"Could not create a link to the file ({r.status_code}): {r.text[:160]}")
        signed = (r.json() or {}).get("signedURL") or (r.json() or {}).get("signedUrl") or ""
        if not signed:
            raise MediaStorageError("Storage returned no link for the file.")
        return signed if signed.startswith("http") else f"{self.base}/storage/v1{signed if signed.startswith('/') else '/' + signed}"

    async def list_files(self, prefix: str, *, private: bool = False) -> list[dict]:
        """Every file directly under `prefix/` as [{"path", "created_at"}]. Pages through the whole folder."""
        out, offset = [], 0
        async with self._client() as c:
            while True:
                r = await c.post(f"{self.base}/storage/v1/object/list/{self._bucket(private)}",
                                 json={"prefix": prefix, "limit": 1000, "offset": offset, "sortBy": {"column": "created_at", "order": "asc"}})
                if r.status_code in (400, 404) and ("not found" in r.text.lower() or r.status_code == 404):   # bucket not created yet => nothing stored
                    return out
                if r.status_code >= 400:
                    raise MediaStorageError(f"Could not list files ({r.status_code}): {r.text[:160]}")
                page = r.json() or []
                out += [{"path": f"{prefix}/{o['name']}", "created_at": o.get("created_at")} for o in page if o.get("id")]     # id is null for sub-folders
                if len(page) < 1000:
                    return out
                offset += 1000

    async def delete(self, paths: list[str], *, private: bool = False) -> int:
        """Delete these exact files. Returns how many the server reports deleted."""
        if not paths:
            return 0
        done = 0
        async with self._client() as c:
            for i in range(0, len(paths), 100):
                r = await c.request("DELETE", f"{self.base}/storage/v1/object/{self._bucket(private)}", json={"prefixes": paths[i:i + 100]})
                if r.status_code >= 400:
                    raise MediaStorageError(f"Could not delete files ({r.status_code}): {r.text[:160]}")
                done += len(r.json() or [])
        return done


class MemoryMediaStorage:
    """Tests and the offline demo. Private files are kept apart and reachable only through a signed, expiring link."""
    def __init__(self, base: str = "https://media.test/public", clock=None):
        self.base, self.files, self.created = base, {}, {}
        self.private_files: dict[str, tuple[bytes, str]] = {}
        self._key = secrets.token_bytes(32)
        self._clock = clock or (lambda: time.time())

    def public_url(self, path: str) -> str:
        return f"{self.base}/{path}"

    async def put(self, path: str, data: bytes, content_type: str, *, private: bool = False) -> str:
        if private:
            self.private_files[path] = (data, content_type)
            return path
        self.files[path] = (data, content_type)
        self.created.setdefault(path, datetime.now(timezone.utc).isoformat())
        return self.public_url(path)

    def _sig(self, path: str, exp: int) -> str:
        return hmac.new(self._key, f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]

    async def signed_url(self, path: str, seconds: int = 600) -> str:
        if path not in self.private_files:
            raise MediaStorageError("No such file.")
        exp = int(self._clock()) + int(seconds)
        return f"{self.base}-private/{quote(path)}?exp={exp}&sig={self._sig(path, exp)}"

    def open_signed(self, path: str, exp: str, sig: str):
        """The demo server's private route: the bytes, only for a valid, unexpired signature."""
        try:
            e = int(exp)
        except (TypeError, ValueError):
            return None
        if e < int(self._clock()) or not hmac.compare_digest(self._sig(path, e), sig or ""):
            return None
        return self.private_files.get(path)

    async def list_files(self, prefix: str, *, private: bool = False) -> list[dict]:
        if private:
            return [{"path": p, "created_at": None} for p in sorted(self.private_files) if p.startswith(prefix + "/")]
        return [{"path": p, "created_at": self.created.get(p)} for p in sorted(self.files) if p.startswith(prefix + "/")]

    async def delete(self, paths: list[str], *, private: bool = False) -> int:
        store = self.private_files if private else self.files
        gone = [p for p in paths if p in store]
        for p in gone:
            store.pop(p, None)
            if not private:
                self.created.pop(p, None)
        return len(gone)
