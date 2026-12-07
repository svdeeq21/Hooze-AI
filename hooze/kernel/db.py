"""Tenant-scoped database access.

THE structural fix for the audit's H6 ("no multi-tenancy anywhere"). Instead of
trusting every query in ~150 call sites to remember `.eq("tenant_id", ...)`,
all tenant data goes through `TenantDB`, which:

  * injects `tenant_id` on every insert,
  * appends `.eq("tenant_id", ...)` to every select/update/delete,
  * refuses to touch global tables (those need `PlatformDB`, used only by
    code that legitimately runs *before* a tenant is known, e.g. resolving an
    inbound webhook's channel -> tenant).

A forgotten filter therefore becomes impossible to write, not merely unlikely.
The database backs this up with composite FKs + deny-all RLS (see migrations).
"""
from __future__ import annotations
import asyncio
from typing import Any, Optional

# Tables that are NOT scoped by tenant_id. Everything else is.
GLOBAL_TABLES = frozenset({"tenants", "channels", "api_keys", "demo_links",   # demo_links: looked up by token before the tenant is known
                           "listing_feed_keys"})                                 # website feed keys: looked up by hash before the tenant is known


class TenantScopeError(RuntimeError):
    pass


def is_unique_violation(exc: BaseException) -> bool:
    """True ONLY for a Postgres unique-constraint violation (SQLSTATE 23505).

    Idempotency claims and get-or-create races rely on the DB unique index; anything ELSE that fails (connection reset,
    check-constraint, FK, timeout) is a real error and must never be reported as "duplicate" - that silently dropped
    customer messages. Matches supabase/postgrest-py (`.code`), the raw dict-in-message form, and Postgres' own text.
    """
    if getattr(exc, "code", None) == "23505":
        return True
    msg = str(exc).lower()
    return "23505" in msg or "duplicate key value violates unique constraint" in msg


def first(result: Any) -> Optional[dict]:
    """First row of a supabase-py result, or None. Avoids `.single()`, which raises on 0 rows."""
    data = getattr(result, "data", None)
    if not data:
        return None
    return data[0] if isinstance(data, list) else data


class _ScopedTable:
    def __init__(self, raw, tenant_id: str):
        self._raw, self._tid = raw, tenant_id

    def select(self, *a, **k):
        return self._raw.select(*a, **k).eq("tenant_id", self._tid)

    def insert(self, payload, **k):
        rows = payload if isinstance(payload, list) else [payload]
        scoped = [{**r, "tenant_id": self._tid} for r in rows]
        return self._raw.insert(scoped if isinstance(payload, list) else scoped[0], **k)

    def update(self, payload, **k):
        if "tenant_id" in payload and payload["tenant_id"] != self._tid:
            raise TenantScopeError("cannot re-parent a row to another tenant")
        return self._raw.update(payload, **k).eq("tenant_id", self._tid)

    def delete(self, *a, **k):
        return self._raw.delete(*a, **k).eq("tenant_id", self._tid)


class TenantDB:
    def __init__(self, client: Any, tenant_id: str):
        if not tenant_id:
            raise TenantScopeError("TenantDB requires a tenant_id")
        self._client, self.tenant_id = client, str(tenant_id)

    def table(self, name: str) -> _ScopedTable:
        if name in GLOBAL_TABLES:
            raise TenantScopeError(f"'{name}' is a global table; use PlatformDB")
        return _ScopedTable(self._client.table(name), self.tenant_id)

    def rpc(self, name: str, params: dict | None = None):
        # Every tenant-scoped RPC takes p_tenant_id as its first argument.
        # The scoped tenant is applied LAST, so a caller-supplied p_tenant_id can never redirect the call to another tenant (audit HZ-025).
        return self._client.rpc(name, {**(params or {}), "p_tenant_id": self.tenant_id})


class PlatformDB:
    """Unscoped access. Only for global tables and platform jobs. Grep for it in review."""
    def __init__(self, client: Any):
        self.client = client

    def table(self, name: str):
        return self.client.table(name)

    def rpc(self, name: str, params: dict | None = None):
        return self.client.rpc(name, params or {})

    def for_tenant(self, tenant_id: str) -> TenantDB:
        return TenantDB(self.client, tenant_id)


async def fetch_all(make_query, page: int = 1000, max_rows: int = 200_000) -> list[dict]:
    """Every row of a query, page by page. PostgREST (Supabase) silently CUTS a response at its max-rows setting (1,000 by default), so
    an unpaged read of a big table looks complete and is not (audit HZ-001). `make_query()` must return a FRESH query each call."""
    out: list[dict] = []
    start = 0
    while start < max_rows:
        rows = (await make_query().range(start, start + page - 1).execute()).data or []
        out += rows
        if len(rows) < page:
            break
        start += page
    return out


_client: Any = None
_client_lock: Optional[asyncio.Lock] = None


async def get_client() -> Any:
    """The one shared *async* supabase client, built once even if several callers ask at the same moment (audit HZ-032: there was no
    lock, so two could each build one and one was leaked). It speaks HTTP to PostgREST; `close_client()` releases its connections."""
    global _client, _client_lock
    if _client is not None:
        return _client
    if _client_lock is None:
        _client_lock = asyncio.Lock()
    async with _client_lock:
        if _client is None:
            from supabase import create_async_client  # lazy: tests never need the package
            from hooze.settings import get_settings
            s = get_settings()
            _client = await create_async_client(s.supabase_url, s.supabase_service_role_key)
    return _client


async def close_client() -> None:
    """On shutdown: close the shared client's HTTP connections (database and storage) instead of leaving them to the garbage collector."""
    global _client
    c, _client = _client, None
    if c is None:
        return
    for part in ("_postgrest", "_storage"):
        close = getattr(getattr(c, part, None), "aclose", None)
        if close:
            try:
                await close()
            except Exception:
                pass
