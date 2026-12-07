"""Dependency container + auth. The container is built once at startup (or injected in tests)."""
from __future__ import annotations
import functools, hmac, time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from fastapi import Header, HTTPException, Request

from hooze.kernel.db import PlatformDB, first
from hooze.security import Principal, Vault, sha256_hex


@dataclass
class Container:
    settings: Any
    pdb: PlatformDB
    llm: Any
    events: Any
    adapters: Any
    configs: Any
    pipeline: Any
    vault: Optional[Vault]
    payments_for: Callable[[str], Awaitable[Any]]      # tenant_id -> PaymentProvider (raises if not connected)
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    inbox: Any = None            # durable inbound queue (runtime/inbox.py); None => legacy in-memory background task
    maintenance: Any = None      # recovery + monitoring loop
    alerts: Any = None           # AlertManager
    media: Any = None            # media storage (hooze/media/storage.py); None => uploads answer 503
    writers: Any = None          # background batch writers (events, usage) flushed on shutdown
    key_cache: dict = field(default_factory=dict)   # API key hash -> (looked up at, row, tenant status); see _principal
    feed_rate: dict = field(default_factory=dict)   # website feed key id -> recent request times (rate limit, per server)
    fetch_transport: Any = None  # httpx transport for downloading website photos (tests inject one; None = the real network)
    fetch_resolver: Any = None   # host -> IP addresses for the photo download's private-address check (tests inject one)

    def extras_for(self, tenant_id: str) -> dict:
        return {"payments": functools.partial(self.payments_for, tenant_id)}


def get_container(request: Request) -> Container:
    return request.app.state.container


async def build_container(settings) -> Container:
    """Production wiring. Kept out of import time so tests never need supabase / google-genai."""
    from hooze.channels.base import AdapterFactory
    from hooze.kernel.db import get_client
    from hooze.kernel.events import BufferedInserter, EventBus, buffered_db_sink, stdout_sink
    from hooze.llm.gateway import build_default_gateway
    from hooze.payments.paystack import PaystackProvider
    from hooze.runtime.pipeline import ConfigLoader, Pipeline

    pdb = PlatformDB(await get_client())
    # Log rows and usage metering are written in background batches, never on the customer's time (see BufferedInserter).
    event_writer, usage_writer = BufferedInserter(pdb, "events"), BufferedInserter(pdb, "usage_events")
    events = EventBus([stdout_sink, buffered_db_sink(event_writer)])
    vault = Vault(settings.vault_master_key)

    async def usage(tenant_id: str, kind: str, qty: float, meta: dict) -> None:
        usage_writer.add({"tenant_id": tenant_id, "kind": kind, "quantity": qty, "metadata": meta})

    llm = build_default_gateway(settings, usage=usage, events=events)
    adapters, configs = AdapterFactory(vault), ConfigLoader(pdb)

    async def payments_for(tenant_id: str):
        row = first(await pdb.table("tenant_integrations").select("*").eq("tenant_id", tenant_id).eq("kind", "paystack").eq("status", "active").limit(1).execute())
        if not row:
            raise LookupError("no payment provider connected")
        return PaystackProvider(vault.decrypt(row["credentials_enc"]), (row.get("config") or {}).get("email_domain", "hooze-orders.com"))

    c = Container(settings=settings, pdb=pdb, llm=llm, events=events, adapters=adapters, configs=configs, pipeline=None, vault=vault, payments_for=payments_for)
    c.writers = [event_writer, usage_writer]
    from hooze.llm.transcription import GroqWhisper
    transcriber = GroqWhisper(settings.groq_api_key) if settings.groq_api_key else None
    if settings.supabase_url and settings.supabase_service_role_key:
        from hooze.media.storage import SupabaseMediaStorage
        c.media = SupabaseMediaStorage(settings.supabase_url, settings.supabase_service_role_key, settings.media_bucket, settings.media_max_video_mb)
    c.pipeline = Pipeline(platform_db=pdb, llm=llm, events=events, adapters=adapters, configs=configs, settings=settings, extras_for=c.extras_for, transcriber=transcriber)

    from hooze.alerts import AlertManager, build_sinks
    from hooze.runtime.inbox import Inbox
    from hooze.runtime.maintenance import Maintenance
    names: dict[str, str] = {}

    async def name_of(tid: str) -> str:
        if tid not in names:
            row = first(await pdb.table("tenants").select("name").eq("id", tid).limit(1).execute())
            names[tid] = (row or {}).get("name") or tid[:8]
        return names[tid]
    c.alerts = AlertManager(build_sinks(settings, pdb, adapters), c.clock, name_of=name_of, dedupe_window_s=settings.alert_dedupe_minutes * 60)
    c.alerts.bus = events
    events.sinks.append(c.alerts)
    c.inbox = Inbox(pdb, c.pipeline, adapters, events, settings, c.clock)
    c.maintenance = Maintenance(c.inbox, pdb, adapters, events, settings, c.clock, configs=configs)
    return c


# ── auth ────────────────────────────────────────────────────────────────
# API keys are looked up once a minute per key, not on every request (HZ-021). Revoking a key or suspending a client clears it here at
# once; on a second server instance (or a row edited by hand in the database) the change takes effect within KEY_CACHE_SECONDS.
# The cache lives on the app's container, so two apps in one process (tests) never share keys.
KEY_CACHE_SECONDS = 60.0
_mono = time.monotonic                  # the cache clock (tests move it forward)


def forget_api_keys(c: "Container", *, key_id: Optional[str] = None, tenant_id: Optional[str] = None) -> None:
    for h, (_, row, _s) in list(c.key_cache.items()):
        if (key_id and row.get("id") == key_id) or (tenant_id and row.get("tenant_id") == tenant_id):
            c.key_cache.pop(h, None)


def _ts(v) -> datetime:
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


async def _principal(request: Request, x_api_key: Optional[str]) -> Principal:
    c = get_container(request)
    if not x_api_key:
        raise HTTPException(401, "missing API key")
    platform = c.settings.platform_admin_key
    if platform and hmac.compare_digest(x_api_key, platform):        # constant-time (audit M13)
        return Principal(kind="platform")
    h = sha256_hex(x_api_key)
    hit = c.key_cache.get(h)
    if hit and _mono() - hit[0] < KEY_CACHE_SECONDS:
        row, status = hit[1], hit[2]
    else:
        row = first(await c.pdb.table("api_keys").select("*").eq("key_hash", h).limit(1).execute())
        if not row or row.get("revoked_at"):
            raise HTTPException(401, "invalid API key")
        tenant = first(await c.pdb.table("tenants").select("status").eq("id", row["tenant_id"]).limit(1).execute())
        status = (tenant or {}).get("status") or "missing"
        if len(c.key_cache) > 5000:
            c.key_cache.clear()
        c.key_cache[h] = (_mono(), row, status)
    if row.get("revoked_at"):
        raise HTTPException(401, "invalid API key")
    if status in ("suspended", "missing"):
        raise HTTPException(403, "this business's account is suspended")      # a suspension must also stop its keys (audit HZ-021)
    now = c.clock()
    if row.get("expires_at") and _ts(row["expires_at"]) <= now:
        raise HTTPException(401, "this API key has expired; ask Hooze for a new one")
    if not row.get("last_used_at") or now - _ts(row["last_used_at"]) > timedelta(hours=1):
        row["last_used_at"] = now.isoformat()               # sampled: at most one write an hour per key (and none again if it fails)
        try:
            await c.pdb.table("api_keys").update({"last_used_at": row["last_used_at"]}).eq("id", row["id"]).execute()
        except Exception:
            pass                                            # migration 0012 not applied yet: the key still works
    role = row.get("role") or "staff"                       # unknown/missing => least privilege that can still work
    if role not in ("admin", "staff", "viewer"):
        role = "viewer"
    return Principal(kind="tenant", tenant_id=row["tenant_id"], key_id=row["id"], role=role)


async def require_platform(request: Request, x_api_key: Optional[str] = Header(None)) -> Principal:
    p = await _principal(request, x_api_key)
    if p.kind != "platform":
        raise HTTPException(403, "platform key required")
    return p


async def require_tenant(tenant_id: str, request: Request, x_api_key: Optional[str] = Header(None)) -> Principal:
    p = await _principal(request, x_api_key)
    if p.kind == "tenant" and p.tenant_id != tenant_id:
        raise HTTPException(403, "key does not belong to this tenant")   # tenant A can never address tenant B's path
    if p.kind == "tenant" and p.role == "viewer" and request.method not in ("GET", "HEAD", "OPTIONS"):
        raise HTTPException(403, "this key is read-only")
    return p


async def require_tenant_admin(tenant_id: str, request: Request, x_api_key: Optional[str] = Header(None)) -> Principal:
    """Configuration, payment keys and other settings that change how the business runs: platform key or a tenant ADMIN key only."""
    p = await require_tenant(tenant_id, request, x_api_key)
    if p.kind == "tenant" and p.role != "admin":
        raise HTTPException(403, "this key is not allowed to change settings (admin key required)")
    return p
