"""The website feed over HTTP. The rules and the work live in hooze/portal/feed.py; docs/LISTINGS_WEBHOOK.md is the developer guide.

Two kinds of caller:
  * the agency's WEB DEVELOPER, with a website key (`Authorization: Bearer hzl_...`), on /v1/ingest/... only.
    The key is not an API key: it sends listings for its own agency and reads them back, nothing else (no conversations, customers or settings).
  * the agency's managers (portal) and Hooze (platform key): create and revoke keys, read the delivery history, download the developer guide.
"""
from __future__ import annotations
import json, re, time, uuid
from datetime import timedelta
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from hooze.api.deps import _ts, get_container, require_platform
from hooze.api.portal import Ctx, user_ctx
from hooze.capabilities.listings import Inv, forget_vocab
from hooze.kernel.db import first
from hooze.portal import feed
from hooze.portal.matching import alert_matching_leads
from hooze.portal.service import audit, table_missing
from hooze.security import sha256_hex

router = APIRouter()
_mono = time.monotonic                  # the rate limit's clock (tests move it forward)
NO_LISTINGS = ("This agency's assistant isn't set up with a listings catalogue yet, so there is nowhere to put website listings. "
               "Ask Hooze support to switch listings on for the agency.")
_AUTH_HEADERS = {"WWW-Authenticate": "Bearer"}


def _503(e: Exception) -> HTTPException:
    if table_missing(e):
        return HTTPException(503, feed.MIGRATION_HINT_0014)
    raise e


# ════════════════════════════ the developer's key ════════════════════════════
class FeedCaller:
    def __init__(self, c, key: dict, tenant: dict):
        self.c, self.key, self.tenant = c, key, tenant
        self.tid = tenant["id"]
        self.db = c.pdb.for_tenant(self.tid)


async def _resolve_key(c, authorization: Optional[str]) -> FeedCaller:
    raw = authorization.split(" ", 1)[1].strip() if authorization and authorization.lower().startswith("bearer ") and " " in authorization else ""
    if not raw:
        raise HTTPException(401, "Missing key. Send the header 'Authorization: Bearer hzl_...' with the key the agency gave you.", headers=_AUTH_HEADERS)
    if not raw.startswith(feed.KEY_PREFIX) or len(raw) > 200:
        raise HTTPException(401, "That is not a Hooze website key (they start with hzl_).", headers=_AUTH_HEADERS)
    try:
        row = first(await c.pdb.table("listing_feed_keys").select("*").eq("key_hash", sha256_hex(raw)).limit(1).execute())
    except Exception as e:
        raise _503(e)
    if not row or row.get("revoked_at"):
        raise HTTPException(401, "This key is wrong or has been revoked. Ask the agency for a new one.", headers=_AUTH_HEADERS)
    tenant = first(await c.pdb.table("tenants").select("id, name, status").eq("id", row["tenant_id"]).limit(1).execute())
    if not tenant or tenant.get("status") == "suspended":
        raise HTTPException(403, "This agency's Hooze account is suspended, so it can't receive listings.")
    return FeedCaller(c, row, tenant)


async def feed_caller(request: Request, authorization: Optional[str] = Header(None)) -> FeedCaller:
    """Every /v1/ingest call: the key (looked up on every request, so a revoked key stops at once), then the per-key rate limit."""
    c = get_container(request)
    f = await _resolve_key(c, authorization)
    ok, wait = feed.rate_ok(c.feed_rate, f.key["id"], _mono())
    if not ok:
        raise HTTPException(429, f"Too many requests: at most {feed.RATE_PER_MINUTE} a minute per key. Try again in {wait} seconds.",
                            headers={"Retry-After": str(wait)})
    now = c.clock()
    if not f.key.get("last_used_at") or now - _ts(f.key["last_used_at"]) > timedelta(hours=1):
        try:                                          # sampled: at most one write an hour per key
            await c.pdb.table("listing_feed_keys").update({"last_used_at": now.isoformat()}).eq("tenant_id", f.tid).eq("id", f.key["id"]).execute()
        except Exception:
            pass
    return f


async def _inventory(c, tenant_id: str) -> tuple[Optional[Inv], Any]:
    """The agency's listings vocabulary (categories, types, details) from its ACTIVE configuration, or None if it has no listings capability."""
    cfg = await c.configs.load_active(tenant_id)
    caps = (getattr(cfg, "capabilities", None) or {}) if cfg else {}
    live = "listings" in caps and caps["listings"].get("source") != "offerings"      # properties searched from the configuration: no feed
    return (Inv.from_config(caps["listings"], cfg.currency) if live else None), cfg


async def _read_json(request: Request) -> tuple[bytes, Any]:
    too_big = HTTPException(413, f"The request is larger than {feed.MAX_BODY_BYTES // (1024 * 1024)} MB. Send fewer listings per request.")
    cl = request.headers.get("content-length", "")
    if cl.isdigit() and int(cl) > feed.MAX_BODY_BYTES:
        raise too_big
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > feed.MAX_BODY_BYTES:
            raise too_big
    try:
        return bytes(buf), json.loads(bytes(buf))
    except (ValueError, RecursionError):
        raise HTTPException(400, "The body isn't valid JSON.")


def _idem(v: Optional[str]) -> Optional[str]:
    v = (v or "").strip()
    if not v:
        return None
    if len(v) > 200 or not v.isprintable():
        raise HTTPException(400, "Idempotency-Key: at most 200 printable characters (a UUID is ideal).")
    return v


def _clean_ref(ref: str) -> str:
    ref = (ref or "").strip()
    if not ref or len(ref) > 80:
        raise HTTPException(400, "ref: 1 to 80 characters.")
    return ref


async def _log_refused(f: FeedCaller, action: str, e: HTTPException, dry_run: bool) -> None:
    """A refused delivery is recorded too, so the agency can see that its developer's request arrived and why it was turned away."""
    try:
        await feed.log(f.db, key_id=f.key["id"], action=action, status=e.status_code, resp={"ok": False, "error": str(e.detail)[:300]},
                       idem=None, rhash="", dry_run=dry_run, now=f.c.clock())
    except Exception:
        pass


def _for_developer(r: dict, inv: Optional[Inv]) -> dict:
    """What Hooze holds for one listing, as the developer sent it. Team-only details and internal notes are left out: the developer is often
    an outside contractor, and the key only needs to check its own deliveries."""
    private = {a["name"] for a in (inv.attributes if inv else []) if a.get("public") is False}
    attrs = dict(r.get("attributes") or {})
    media = []
    for m in r.get("media") or []:
        if not isinstance(m, dict):
            continue
        state = "failed" if m.get("failed") else "pending" if m.get("pending") else "copied" if m.get("source_url") else "added_in_hooze"
        item = {"type": m.get("type"), "source_url": m.get("source_url"), "state": state}
        if m.get("failed"):
            item["error"] = m.get("error")
        media.append(item)
    p = r.get("price_minor")
    price = None if p is None else (p // 100 if p % 100 == 0 else p / 100)
    return {"ref": r.get("ref"), "title": r.get("title"), "description": r.get("description"), "category": r.get("category"),
            "type": attrs.get("type_detail") or r.get("item_type"), "status": r.get("status"), "price": price, "currency": r.get("currency"),
            "price_period": r.get("price_period"), "location": r.get("location"), "city": r.get("city"),
            "attributes": {k: v for k, v in attrs.items() if k not in private and k != "type_detail"}, "features": r.get("features") or [],
            "media": media, "url": r.get("url"), "source": r.get("source"), "updated_at": r.get("source_updated_at")}


# ════════════════════════════ /v1/ingest: the developer's routes ════════════════════════════
@router.get("/v1/ingest/ping")
async def ingest_ping(f: FeedCaller = Depends(feed_caller)):
    """Check the key works."""
    inv, _ = await _inventory(f.c, f.tid)
    out = {"ok": True, "agency": f.tenant.get("name"), "key": f.key.get("label"), "feed_version": feed.FEED_VERSION, "ready": inv is not None}
    if inv is None:
        out["note"] = NO_LISTINGS
    return out


@router.get("/v1/ingest/schema")
async def ingest_schema(request: Request, authorization: Optional[str] = Header(None)):
    """The request body's JSON Schema. With the agency's key it lists the agency's own categories, types and details."""
    if not authorization:
        return feed.json_schema()
    f = await feed_caller(request, authorization)
    inv, _ = await _inventory(f.c, f.tid)
    return feed.json_schema(feed.spec(inv) if inv else None)


@router.post("/v1/ingest/listings")
async def ingest_listings(request: Request, background: BackgroundTasks, f: FeedCaller = Depends(feed_caller), dry_run: bool = False,
                          idempotency_key: Optional[str] = Header(None)):
    """Create or update listings from the agency's website, matched by the website's own `ref`. Nothing is deleted."""
    c, now = f.c, f.c.clock()
    try:
        idem = None if dry_run else _idem(idempotency_key)
        body, data = await _read_json(request)
        items = data.get("listings") if isinstance(data, dict) else data if isinstance(data, list) else None
        if not isinstance(items, list) or not items:
            raise HTTPException(400, 'Send {"listings": [ ... ]} with at least one listing in it.')
        if len(items) > feed.MAX_ITEMS:
            raise HTTPException(413, f"At most {feed.MAX_ITEMS} listings per request; this one has {len(items)}. Split them into several requests.")
    except HTTPException as e:
        await _log_refused(f, "upsert", e, dry_run)
        raise
    rhash = feed.request_hash("POST", request.url.path, f"dry_run={dry_run}", body)
    try:
        hit = await feed.replay(f.db, idem, rhash)
        if hit:
            return JSONResponse(hit[1], status_code=hit[0], headers={"Idempotent-Replayed": "true"})
        inv, _ = await _inventory(c, f.tid)
        if inv is None:
            raise HTTPException(409, NO_LISTINGS)
        resp, to_copy = await feed.upsert(f.db, inv, items, now=now, dry_run=dry_run)
    except feed.FeedError as e:
        raise HTTPException(e.status, e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise _503(e)
    status = 200 if resp["ok"] else 422
    if not dry_run and to_copy:
        resp["photos"] = {"copying_for": len(to_copy), "info": "Photos are copied in the background. The agency's delivery history in Hooze shows the result."}
    log_id = await feed.log(f.db, key_id=f.key["id"], action="upsert", status=status, resp=resp, idem=idem, rhash=rhash, dry_run=dry_run, now=now)
    if not dry_run and (resp["created"] or resp["updated"]):
        forget_vocab(f.tid)                           # the assistant's place/type vocabulary includes the new listings at once
    if not dry_run and to_copy:
        background.add_task(feed.copy_photos, c, f.tid, to_copy, log_id=log_id)
    if not dry_run:                                   # new or changed on the website: which open leads asked for exactly this?
        fresh = [r["id"] for r in resp.get("results") or [] if r.get("result") in ("created", "updated") and r.get("id")]
        if fresh:
            background.add_task(alert_matching_leads, f.db, inv, fresh, events=c.events, source="website")
    return JSONResponse(resp, status_code=status)


@router.post("/v1/ingest/listings/complete")
async def ingest_complete(request: Request, f: FeedCaller = Depends(feed_caller), dry_run: bool = False, force: bool = False,
                          idempotency_key: Optional[str] = Header(None)):
    """Every ref still on the website. Website listings missing from it are archived (hidden from customers, never deleted)."""
    now = f.c.clock()
    try:
        idem = None if dry_run else _idem(idempotency_key)
        body, data = await _read_json(request)
        refs = data.get("refs") if isinstance(data, dict) else None
        if not isinstance(refs, list):
            raise HTTPException(400, 'Send {"refs": [ every ref still on your website ]}.')
        if not refs:
            raise HTTPException(400, "The list is empty. That would archive every listing your website sent, so it is refused. "
                                     "To take listings down, archive them one at a time (DELETE /v1/ingest/listings/{ref}).")
        if len(refs) > feed.MAX_COMPLETE_REFS:
            raise HTTPException(413, f"At most {feed.MAX_COMPLETE_REFS} refs per request.")
        clean = []
        for i, r in enumerate(refs):
            s = "" if r is None or isinstance(r, (dict, list, bool)) else str(r).strip()
            if not s or len(s) > 80:
                raise HTTPException(400, f"refs[{i}]: each ref must be a string or number of 1 to 80 characters.")
            clean.append(s)
    except HTTPException as e:
        await _log_refused(f, "complete", e, dry_run)
        raise
    rhash = feed.request_hash("POST", request.url.path, f"dry_run={dry_run}&force={force}", body)
    try:
        hit = await feed.replay(f.db, idem, rhash)
        if hit:
            return JSONResponse(hit[1], status_code=hit[0], headers={"Idempotent-Replayed": "true"})
        resp = await feed.complete(f.db, clean, now=now, dry_run=dry_run, force=force)
    except feed.FeedError as e:
        err = HTTPException(e.status, e.message)
        if e.status == 409 and "archive" in e.message:
            await _log_refused(f, "complete", err, dry_run)
        raise err
    except Exception as e:
        raise _503(e)
    await feed.log(f.db, key_id=f.key["id"], action="complete", status=200, resp=resp, idem=idem, rhash=rhash, dry_run=dry_run, now=now)
    if not dry_run and resp["archived"]:
        forget_vocab(f.tid)
    return resp


@router.get("/v1/ingest/listings/{ref:path}")
async def ingest_get(ref: str, f: FeedCaller = Depends(feed_caller)):
    """What Hooze holds for one listing (including whether its photos were copied)."""
    ref = _clean_ref(ref)
    try:
        row = first(await f.db.table("listings").select("*").eq("ref", ref).limit(1).execute())
    except Exception as e:
        raise _503(e)
    if not row:
        raise HTTPException(404, f"No listing with ref '{ref}'.")
    inv, _ = await _inventory(f.c, f.tid)
    return _for_developer(row, inv)


@router.delete("/v1/ingest/listings/{ref:path}")
async def ingest_delete(ref: str, f: FeedCaller = Depends(feed_caller)):
    """Take one listing off: it is archived (hidden from customers), not deleted. Sending it again brings it back."""
    ref, now = _clean_ref(ref), f.c.clock()
    try:
        resp = await feed.withdraw(f.db, ref, now=now)
    except feed.FeedError as e:
        raise HTTPException(e.status, e.message)
    except Exception as e:
        raise _503(e)
    await feed.log(f.db, key_id=f.key["id"], action="delete", status=200, resp={**resp, "received": 1}, idem=None, rhash="", dry_run=False, now=now)
    forget_vocab(f.tid)
    return resp


# ════════════════════════════ managing keys: the agency (portal) and Hooze (platform) ════════════════════════════
class KeyIn(BaseModel):
    label: str = Field("Website", min_length=1, max_length=80)


def _base(c, request: Request) -> str:
    """The address the developer calls: the configured public API address, else the one this request came in on."""
    return (getattr(c.settings, "public_base_url", "") or str(request.base_url)).rstrip("/")


async def _overview(c, tenant_id: str, base: str) -> dict:
    db = c.pdb.for_tenant(tenant_id)
    try:
        keys = await feed.list_keys(c.pdb, tenant_id)
        dels = await feed.deliveries(db)
        n = (await db.table("listings").select("id", count="exact").eq("source", "website").neq("status", "archived").limit(1).execute()).count
    except Exception as e:
        if table_missing(e):
            return {"available": False, "message": feed.MIGRATION_HINT_0014}
        raise
    inv, _ = await _inventory(c, tenant_id)
    return {"available": True, "listings_enabled": inv is not None, "endpoint": f"{base}/v1/ingest/listings", "schema_url": f"{base}/v1/ingest/schema",
            "keys": keys, "active_keys": sum(1 for k in keys if not k.get("revoked_at")), "max_keys": feed.MAX_KEYS,
            "website_listings": int(n or 0), "deliveries": dels, **({} if inv else {"note": NO_LISTINGS})}


async def _create_key(c, tenant_id: str, label: str, by: str) -> tuple[str, dict]:
    try:
        return await feed.create_key(c.pdb, tenant_id, label=label, created_by=by)
    except feed.FeedError as e:
        raise HTTPException(e.status, e.message)
    except Exception as e:
        raise _503(e)


async def _revoke_key(c, tenant_id: str, key_id: str) -> dict:
    try:
        uuid.UUID(key_id)
    except ValueError:
        raise HTTPException(404, "Key not found.")
    try:
        return await feed.revoke_key(c.pdb, tenant_id, key_id, c.clock())
    except feed.FeedError as e:
        raise HTTPException(e.status, e.message)
    except Exception as e:
        raise _503(e)


async def _guide(c, tenant: dict, base: str) -> dict:
    inv, cfg = await _inventory(c, tenant["id"])
    sp = feed.spec(inv) if inv else {}
    name = (cfg.persona.business_name if cfg else "") or tenant.get("name") or ""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "agency"
    return {"markdown": feed.guide_markdown(sp, endpoint_base=base, business=name), "schema": feed.json_schema(sp or None),
            "filename": f"hooze-listings-feed-{slug}", "listings_enabled": inv is not None}


_KEY_NOTE = "Copy this key now and give it to the website's developer: Hooze shows it only once. Treat it like a password."


@router.get("/v1/portal/website-feed")
async def portal_feed(request: Request, ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    return await _overview(ctx.c, ctx.tid, _base(ctx.c, request))


@router.post("/v1/portal/website-feed/keys")
async def portal_feed_key(body: KeyIn, ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    plain, view = await _create_key(ctx.c, ctx.tid, body.label, ctx.user["id"])
    await ctx.audit("website_feed.key_created", "listing_feed_key", view["id"], {"label": view["label"], "hint": view["hint"]})
    return {"key": plain, "item": view, "note": _KEY_NOTE}


@router.delete("/v1/portal/website-feed/keys/{key_id}")
async def portal_feed_revoke(key_id: str, ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    view = await _revoke_key(ctx.c, ctx.tid, key_id)
    await ctx.audit("website_feed.key_revoked", "listing_feed_key", key_id, {"label": view.get("label"), "hint": view.get("hint")})
    return {"item": view}


@router.get("/v1/portal/website-feed/guide")
async def portal_feed_guide(request: Request, ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    return await _guide(ctx.c, ctx.tenant, _base(ctx.c, request))


async def _tenant_or_404(c, tenant_id: str) -> dict:
    try:
        uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(404, "tenant not found")
    t = first(await c.pdb.table("tenants").select("id, name, status").eq("id", tenant_id).limit(1).execute())
    if not t:
        raise HTTPException(404, "tenant not found")
    return t


@router.get("/v1/platform/tenants/{tenant_id}/website-feed", dependencies=[Depends(require_platform)])
async def platform_feed(tenant_id: str, request: Request):
    c = get_container(request)
    await _tenant_or_404(c, tenant_id)
    return await _overview(c, tenant_id, _base(c, request))


@router.post("/v1/platform/tenants/{tenant_id}/website-feed/keys", dependencies=[Depends(require_platform)])
async def platform_feed_key(tenant_id: str, body: KeyIn, request: Request):
    c = get_container(request)
    await _tenant_or_404(c, tenant_id)
    plain, view = await _create_key(c, tenant_id, body.label, "platform")
    await audit(c.pdb.for_tenant(tenant_id), actor_type="platform", actor_id="platform", action="website_feed.key_created", entity_type="listing_feed_key",
                entity_id=view["id"], data={"label": view["label"], "hint": view["hint"]}, events=c.events)
    return {"key": plain, "item": view, "note": _KEY_NOTE}


@router.delete("/v1/platform/tenants/{tenant_id}/website-feed/keys/{key_id}", dependencies=[Depends(require_platform)])
async def platform_feed_revoke(tenant_id: str, key_id: str, request: Request):
    c = get_container(request)
    await _tenant_or_404(c, tenant_id)
    view = await _revoke_key(c, tenant_id, key_id)
    await audit(c.pdb.for_tenant(tenant_id), actor_type="platform", actor_id="platform", action="website_feed.key_revoked", entity_type="listing_feed_key",
                entity_id=key_id, data={"label": view.get("label"), "hint": view.get("hint")}, events=c.events)
    return {"item": view}


@router.get("/v1/platform/tenants/{tenant_id}/website-feed/guide", dependencies=[Depends(require_platform)])
async def platform_feed_guide(tenant_id: str, request: Request):
    c = get_container(request)
    return await _guide(c, await _tenant_or_404(c, tenant_id), _base(c, request))
