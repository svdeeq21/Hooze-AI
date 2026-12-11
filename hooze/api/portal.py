"""Agency portal API (/v1/portal/*) and the platform endpoints that create agency accounts.

Separation of duties:
  * The PLATFORM operator (x-api-key = PLATFORM_ADMIN_KEY) creates agencies, their first owner, and switches an agency's inventory
    to the listings table. Nothing under /v1/portal accepts the platform key.
  * AGENCY staff sign in with e-mail + password (Authorization: Bearer <session token>). Their tenant comes from their account,
    never from the URL or the request body, so one agency cannot address another's data: every query goes through TenantDB.
  * Roles are checked here, server-side, per endpoint (hooze/portal/perms.py). The UI hiding a button is a convenience only.
Every change is written to the audit log with the acting user.
"""
from __future__ import annotations
import asyncio, re, secrets, uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from hooze.api.deps import get_container, require_platform
from hooze.capabilities.booking import BookingConflict, BookingNotAllowed
from hooze.capabilities.handoff import DEFAULT_HANDBACK_HOURS, set_ai_paused
from hooze.capabilities.listings import Inv, forget_vocab
from hooze.kernel.db import first, is_unique_violation
from hooze.media.processing import MediaError, process as process_media
from hooze.media.storage import MediaStorageError
from hooze.portal import perms
from hooze.portal.auth import AuthError, PortalAuth, normalize_email, public_user
from hooze.portal.matching import alert_matching_leads
from hooze.portal.reply_watch import DEFAULT_REPLY_TARGET_MINUTES, MIN_TARGET, target_of
from hooze.portal.xlsx import MAX_UPLOAD as XLSX_MAX, XlsxError, read_xlsx
from hooze.portal.service import CLOSED, STAGES, audit, lead_event, lead_for_contact, notify, table_missing
from hooze.runtime.store import ConversationStore
from hooze.runtime.tenant_runtime import build_tenant_runtime

router = APIRouter()
LISTING_STATUSES = ("available", "unavailable", "reserved", "sold", "rented", "archived")
MIGRATION_HINT = "The agency portal needs database migration 0011 (migrations/0011_agency_portal.sql). Ask Hooze support to apply it."
MIGRATION_HINT_0012 = "Team documents need database migration 0012 (migrations/0012_returning_customers_and_hardening.sql). Ask Hooze support to apply it."


def _http12(e: Exception) -> HTTPException:
    return HTTPException(503, MIGRATION_HINT_0012) if table_missing(e) else _http(e)


class Ctx:
    def __init__(self, c, user: dict, tenant: dict, session_id: str):
        self.c, self.user, self.tenant, self.session_id = c, user, tenant, session_id
        self.db = c.pdb.for_tenant(tenant["id"])
        self.tid = tenant["id"]

    @property
    def role(self) -> str:
        return self.user.get("role", "viewer")

    def require(self, perm: str) -> None:
        if not perms.can(self.role, perm):
            raise HTTPException(403, "Your role doesn't allow this. Ask an agency owner or administrator.")

    async def audit(self, action: str, entity_type: str = "", entity_id: str = "", data: Optional[dict] = None) -> None:
        await audit(self.db, actor_type="user", actor_id=self.user["id"], action=action, entity_type=entity_type, entity_id=entity_id, data=data, events=self.c.events)


def _auth(c) -> PortalAuth:
    return PortalAuth(c.pdb, c.clock)


def _bearer(authorization: Optional[str]) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Please sign in.")
    return authorization.split(" ", 1)[1].strip()


def _http(e: Exception) -> HTTPException:
    if isinstance(e, AuthError):
        return HTTPException(e.status, str(e))
    if table_missing(e):
        return HTTPException(503, MIGRATION_HINT)
    raise e


async def user_ctx(request: Request, authorization: Optional[str] = Header(None)) -> Ctx:
    c = get_container(request)
    try:
        s = await _auth(c).resolve(_bearer(authorization))
    except HTTPException:
        raise
    except Exception as e:
        raise _http(e)
    return Ctx(c, s.user, s.tenant, s.session_id)


async def _page(q, page: int, size: int) -> tuple[list[dict], int]:
    size = min(max(size, 1), 100)
    res = await q.range((max(page, 1) - 1) * size, max(page, 1) * size - 1).execute()
    return res.data or [], int(res.count or 0) if res.count is not None else len(res.data or [])


async def _contacts(db, ids: list[str]) -> dict[str, dict]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    rows = (await db.table("contacts").select("id, phone, display_name, ai_paused, opted_out, attributes").in_("id", ids).execute()).data or []
    return {r["id"]: {"id": r["id"], "phone": r["phone"], "name": r.get("display_name"), "ai_paused": r.get("ai_paused"), "opted_out": r.get("opted_out")} for r in rows}


async def _users_by_id(db) -> dict[str, dict]:
    rows = (await db.table("agency_users").select("id, name, email, role, is_active, is_available").execute()).data or []
    return {r["id"]: r for r in rows}


async def _count(q) -> int:
    return int((await q.limit(1).execute()).count or 0)


# ════════════════════════════ authentication ════════════════════════════
class LoginIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


class RedeemIn(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=200)
    name: Optional[str] = Field(None, max_length=120)


class ForgotIn(BaseModel):
    email: str = Field(max_length=320)


@router.post("/v1/portal/auth/login")
async def login(body: LoginIn, request: Request):
    c = get_container(request)
    try:
        token, s = await _auth(c).login(body.email, body.password, request.headers.get("user-agent", ""))
    except Exception as e:
        raise _http(e)
    await audit(c.pdb.for_tenant(s.tenant["id"]), actor_type="user", actor_id=s.user["id"], action="auth.login", events=c.events)
    return {"token": token, "user": public_user(s.user), "tenant": {"id": s.tenant["id"], "name": s.tenant["name"], "slug": s.tenant["slug"]}}


@router.post("/v1/portal/auth/logout")
async def logout(ctx: Ctx = Depends(user_ctx)):
    await _auth(ctx.c).logout(ctx.session_id)
    await ctx.audit("auth.logout")
    return {"ok": True}


@router.post("/v1/portal/auth/accept-invite")
async def accept_invite(body: RedeemIn, request: Request):
    c = get_container(request)
    try:
        user = await _auth(c).redeem(body.token, "invite", body.password, body.name)
    except Exception as e:
        raise _http(e)
    await audit(c.pdb.for_tenant(user["tenant_id"]), actor_type="user", actor_id=user["id"], action="auth.invite_accepted", events=c.events)
    return {"ok": True, "email": user.get("email")}


@router.post("/v1/portal/auth/reset")
async def reset_password(body: RedeemIn, request: Request):
    c = get_container(request)
    try:
        user = await _auth(c).redeem(body.token, "reset", body.password)
    except Exception as e:
        raise _http(e)
    await audit(c.pdb.for_tenant(user["tenant_id"]), actor_type="user", actor_id=user["id"], action="auth.password_reset", events=c.events)
    return {"ok": True, "email": user.get("email")}


@router.post("/v1/portal/auth/forgot")
async def forgot_password(body: ForgotIn, request: Request):
    """No e-mail service is configured, so a reset is issued by the agency's owners/administrators (Agents page -> Reset link) or by
    Hooze support. This tells them someone asked. The answer is the same whether or not the address exists (no account discovery)."""
    c = get_container(request)
    try:
        email = normalize_email(body.email)
        user = first(await c.pdb.table("agency_users").select("id, tenant_id, name, email, is_active").eq("email", email).limit(1).execute())
        if user and user.get("is_active"):
            await notify(c.pdb.for_tenant(user["tenant_id"]), kind="password_reset_request", title=f"{user.get('name') or email} asked to reset their password",
                         body="Open Agents and send them a reset link.", link="/agents", events=c.events)
    except AuthError:
        pass
    except Exception as e:
        if table_missing(e):
            raise HTTPException(503, MIGRATION_HINT)
        raise
    return {"ok": True, "message": "If that address has an account, your agency's administrator has been asked to send you a reset link."}


# ════════════════════════════ me ════════════════════════════
def _branding(cfg) -> dict:
    caps = (cfg.capabilities if cfg else {}) or {}
    inv = caps.get("listings") or {}
    live = bool(inv) and inv.get("source") != "offerings"          # properties searched from the configuration are still managed there
    return {"business_name": cfg.persona.business_name if cfg else "", "timezone": cfg.timezone if cfg else "Africa/Lagos", "currency": cfg.currency if cfg else "NGN",
            "inventory_source": "listings" if live else "config", "noun": inv.get("noun") or "listing",
            "booking_label": (caps.get("booking") or {}).get("subject_label") or "inspection", "booking_enabled": "booking" in caps,
            "categories": list((inv.get("categories") or {}).keys()), "item_types": list((inv.get("item_types") or {}).keys()),
            "attributes": [{k: a.get(k) for k in ("name", "label", "type", "values", "public")} for a in inv.get("attributes") or []],
            "features": list((inv.get("features") or {}).keys())}


@router.get("/v1/portal/me")
async def me(ctx: Ctx = Depends(user_ctx)):
    cfg = await ctx.c.configs.load_active(ctx.tid)
    return {"user": public_user(ctx.user), "tenant": {"id": ctx.tid, "name": ctx.tenant["name"], "slug": ctx.tenant["slug"], "status": ctx.tenant["status"]},
            "permissions": sorted(p for p in perms.PERMS if perms.can(ctx.role, p)), "branding": _branding(cfg)}


class MeIn(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    phone: Optional[str] = Field(None, max_length=30)
    is_available: Optional[bool] = None
    notification_prefs: Optional[dict[str, Any]] = None


@router.patch("/v1/portal/me")
async def update_me(body: MeIn, ctx: Ctx = Depends(user_ctx)):
    patch = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if "name" in patch:
        patch["name"] = patch["name"].strip()
    if "notification_prefs" in patch:
        muted = [str(k)[:40] for k in (patch["notification_prefs"].get("muted") or [])][:30]
        patch["notification_prefs"] = {"muted": muted}
    if patch:
        await ctx.db.table("agency_users").update(patch).eq("id", ctx.user["id"]).execute()
        await ctx.audit("user.update_self", "agency_user", ctx.user["id"], {"fields": sorted(patch)})
    return {"user": public_user({**ctx.user, **patch})}


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


@router.post("/v1/portal/me/password")
async def change_password(body: PasswordIn, ctx: Ctx = Depends(user_ctx)):
    try:
        await _auth(ctx.c).change_password(ctx.user, body.current, body.new, ctx.session_id)
    except Exception as e:
        raise _http(e)
    await ctx.audit("user.password_changed", "agency_user", ctx.user["id"])
    return {"ok": True}


class OnboardingIn(BaseModel):
    status: Literal["in_progress", "completed", "skipped", "restart"]
    step: int = Field(0, ge=0, le=50)


@router.put("/v1/portal/me/onboarding")
async def save_onboarding(body: OnboardingIn, ctx: Ctx = Depends(user_ctx)):
    state = {"status": "in_progress" if body.status == "restart" else body.status, "step": 0 if body.status == "restart" else body.step,
             "at": ctx.c.clock().isoformat()}
    await ctx.db.table("agency_users").update({"onboarding": state}).eq("id", ctx.user["id"]).execute()
    return {"onboarding": state}


# ════════════════════════════ overview ════════════════════════════
@router.get("/v1/portal/overview")
async def overview(ctx: Ctx = Depends(user_ctx)):
    db, now = ctx.db, ctx.c.clock()
    try:
        listings = {s: await _count(db.table("listings").select("id", count="exact").eq("status", s)) for s in LISTING_STATUSES if s != "archived"}
        leads_rows = (await db.table("leads").select("stage, priority, assigned_user_id, created_at, next_follow_up_at").execute()).data or []
        week = (now - timedelta(days=7)).isoformat()
        pending = await _count(db.table("bookings").select("id", count="exact").eq("status", "pending"))
        upcoming_rows = (await db.table("bookings").select("*").eq("status", "confirmed").gte("scheduled_at", now.isoformat())
                         .lte("scheduled_at", (now + timedelta(days=7)).isoformat()).order("scheduled_at").limit(8).execute()).data or []
    except Exception as e:
        raise _http(e)
    handoff = await _count(db.table("conversations").select("id", count="exact").eq("status", "handoff"))
    since = (now - timedelta(hours=24)).isoformat()
    inbound_24h = await _count(db.table("messages").select("id", count="exact").eq("direction", "inbound").gte("created_at", since))
    replies_24h = await _count(db.table("messages").select("id", count="exact").eq("direction", "outbound").eq("sender_type", "bot").gte("created_at", since))
    open_leads = [l for l in leads_rows if l["stage"] not in CLOSED]
    lids = [b["listing_id"] for b in upcoming_rows if b.get("listing_id")]
    listing_titles = {r["id"]: r["title"] for r in ((await db.table("listings").select("id, title").in_("id", lids).execute()).data or [])} if lids else {}
    contacts = await _contacts(db, [b["contact_id"] for b in upcoming_rows])
    return {
        "listings": listings, "listings_total": sum(listings.values()),
        "leads": {"open": len(open_leads), "new_7d": sum(1 for l in leads_rows if (l.get("created_at") or "") >= week),
                  "by_stage": {s: sum(1 for l in leads_rows if l["stage"] == s) for s in STAGES},
                  "urgent": sum(1 for l in open_leads if l.get("priority") == "urgent"),
                  "unassigned": sum(1 for l in open_leads if not l.get("assigned_user_id")),
                  "mine": sum(1 for l in open_leads if l.get("assigned_user_id") == ctx.user["id"]),
                  "follow_ups_due": sum(1 for l in open_leads if l.get("next_follow_up_at") and l["next_follow_up_at"] <= now.isoformat()),
                  "won": sum(1 for l in leads_rows if l["stage"] == "won")},
        "inspections": {"pending": pending, "upcoming": [{**b, "contact": contacts.get(b["contact_id"]), "listing_title": listing_titles.get(b.get("listing_id"))} for b in upcoming_rows]},
        "conversations": {"needs_person": handoff, "inbound_24h": inbound_24h, "assistant_replies_24h": replies_24h},
    }


# ════════════════════════════ listings ════════════════════════════
class ListingIn(BaseModel):
    ref: Optional[str] = Field(None, max_length=80)
    title: str = Field(min_length=1, max_length=300)
    description: str = Field("", max_length=5000)
    category: Optional[str] = Field(None, max_length=40)
    item_type: Optional[str] = Field(None, max_length=60)
    status: Literal["available", "unavailable", "reserved", "sold", "rented", "archived"] = "available"
    price_minor: Optional[int] = Field(None, ge=0, le=10**15)
    currency: str = Field("NGN", min_length=3, max_length=3)
    price_period: Optional[Literal["total", "year", "month", "week", "night"]] = None
    location: Optional[str] = Field(None, max_length=120)
    city: Optional[str] = Field(None, max_length=120)
    attributes: dict[str, Any] = Field(default_factory=dict)
    features: list[str] = Field(default_factory=list, max_length=40)
    media: list[dict] = Field(default_factory=list, max_length=30)
    url: Optional[str] = Field(None, max_length=500)
    internal_notes: Optional[str] = Field(None, max_length=5000)
    assigned_user_id: Optional[str] = None


def _clean_listing(d: dict) -> dict:
    """Normalise the fields PRESENT in `d` (an update only touches what it sends: a CSV without a notes column keeps the notes)."""
    out = dict(d)
    for k in ("title", "description", "location", "city", "url", "internal_notes", "category", "item_type", "ref"):
        if isinstance(out.get(k), str):
            out[k] = out[k].strip() or (None if k not in ("title", "description") else out[k].strip())
    if out.get("category"):
        out["category"] = out["category"].lower()
    if out.get("item_type"):
        out["item_type"] = out["item_type"].lower()
    if "features" in out:
        out["features"] = [f.strip().lower()[:60] for f in out.get("features") or [] if f and f.strip()]
    if "media" in out:
        media = []
        for m in out.get("media") or []:
            url = str((m or {}).get("url") or "").strip()
            if url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost"):
                item = {"type": (m.get("type") if m.get("type") in ("image", "video", "document") else "image"), "url": url[:1000]}
                src = str(m.get("source_url") or "")
                if src.startswith("https://"):            # a photo the website feed copied: keep where it came from, so it isn't copied again
                    item["source_url"] = src[:1000]
                    if m.get("pending"):
                        item |= {"pending": True, "tries": int(m.get("tries") or 0)}
                media.append(item)
        out["media"] = media
    if out.get("url") and not str(out["url"]).startswith(("https://", "http://")):
        raise HTTPException(422, "The link must start with https://")
    if "attributes" in out:
        out["attributes"] = {str(k)[:60]: (v if isinstance(v, (int, float, bool)) or v is None else str(v)[:300]) for k, v in (out.get("attributes") or {}).items()}
    return out


def _keep_media_origin(new_media: list, cur_media: Optional[list]) -> list:
    """An edit form sends photos back as plain links. A photo the website feed copied must keep `source_url` (and a pending one its retry
    state), or the website's next delivery would see it as new: it would download it again and the listing would show it twice. Website
    photos that could not be copied have no link at all (they are never shown) and stay on record, so they are not downloaded again either."""
    by_url = {m.get("url"): m for m in cur_media or [] if isinstance(m, dict) and m.get("url") and m.get("source_url")}
    out = []
    for m in new_media:
        old = by_url.get(m.get("url"))
        if old and not m.get("source_url"):
            m = {**m, "source_url": old["source_url"], **({"pending": True, "tries": int(old.get("tries") or 0)} if old.get("pending") else {})}
        out.append(m)
    failed = [m for m in cur_media or [] if isinstance(m, dict) and m.get("failed") and not m.get("url") and m.get("source_url")]
    return (out + failed)[:30]


def _listing_view(r: dict, users: Optional[dict] = None) -> dict:
    return {**r, "assignee": (users or {}).get(r.get("assigned_user_id"), {}).get("name") if r.get("assigned_user_id") else None}


def _new_ref() -> str:
    return "H-" + secrets.token_hex(3).upper()


@router.get("/v1/portal/listings")
async def list_listings(ctx: Ctx = Depends(user_ctx), status: Optional[str] = None, category: Optional[str] = None, q: Optional[str] = None,
                        page: int = 1, page_size: int = 25):
    try:
        query = ctx.db.table("listings").select("*", count="exact")
        if status and status != "all":
            query = query.eq("status", status)
        elif not status:
            query = query.neq("status", "archived")
        if category:
            query = query.eq("category", category)
        if q and q.strip():
            query = query.ilike("title", f"%{re.sub(r'[%_,()]', ' ', q.strip())[:60]}%")
        rows, total = await _page(query.order("updated_at", desc=True), page, page_size)
        users = await _users_by_id(ctx.db)
    except Exception as e:
        raise _http(e)
    return {"items": [_listing_view(r, users) for r in rows], "total": total, "page": page}


# what makes a listing worth checking against open leads again when it changes
MATCH_FIELDS = {"status", "price_minor", "category", "item_type", "location", "city", "attributes", "features", "title"}


async def match_leads_later(c, tid: str, db, background: BackgroundTasks, listing_ids: list[str], source: str) -> None:
    """After the response: tell the team which open leads these listings match (hooze/portal/matching.py). Never slows the request."""
    if not listing_ids:
        return
    cfg = await c.configs.load_active(tid)
    lc = (cfg.capabilities or {}).get("listings") if cfg else None
    if lc and lc.get("source") != "offerings":
        background.add_task(alert_matching_leads, db, Inv.from_config(lc, cfg.currency), listing_ids, events=c.events, source=source)


@router.post("/v1/portal/listings")
async def create_listing(body: ListingIn, background: BackgroundTasks, ctx: Ctx = Depends(user_ctx)):
    ctx.require("listings.write")
    row = _clean_listing(body.model_dump())
    row["ref"] = row.get("ref") or _new_ref()
    row |= {"created_by": ctx.user["id"], "updated_by": ctx.user["id"], "status_changed_at": ctx.c.clock().isoformat()}
    try:
        out = (await ctx.db.table("listings").insert(row).execute()).data[0]
    except Exception as e:
        if is_unique_violation(e):
            raise HTTPException(409, f"Another listing already uses the reference {row['ref']}.")
        raise _http(e)
    forget_vocab(ctx.tid)
    await ctx.audit("listing.create", "listing", out["id"], {"ref": out["ref"], "title": out["title"]})
    if out.get("status") == "available":
        await match_leads_later(ctx.c, ctx.tid, ctx.db, background, [out["id"]], "portal")
    return out


class BulkIn(BaseModel):
    items: list[ListingIn] = Field(max_length=2000)


@router.post("/v1/portal/listings/bulk")
async def bulk_upsert(body: BulkIn, background: BackgroundTasks, ctx: Ctx = Depends(user_ctx)):
    """CSV / spreadsheet import: create new references, update existing ones (matched by `ref`). Nothing is deleted."""
    ctx.require("listings.write")
    try:
        existing = {}
        start = 0
        while True:
            rows = (await ctx.db.table("listings").select("id, ref").range(start, start + 999).execute()).data or []
            existing |= {r["ref"]: r["id"] for r in rows}
            if len(rows) < 1000:
                break
            start += 1000
        created = updated = 0
        errors: list[str] = []
        touched: list[str] = []                       # available after the import: checked against open leads afterwards
        for i, it in enumerate(body.items, 1):
            try:
                ref = (it.ref or "").strip()
                if ref and ref in existing:          # update ONLY the columns this row provides
                    row = _clean_listing(it.model_dump(exclude_unset=True))
                    row.pop("ref", None)
                    if "media" in row:
                        cur_media = (first(await ctx.db.table("listings").select("media").eq("id", existing[ref]).limit(1).execute()) or {}).get("media")
                        row["media"] = _keep_media_origin(row["media"], cur_media)
                    await ctx.db.table("listings").update({**row, "updated_by": ctx.user["id"]}).eq("id", existing[ref]).execute(); updated += 1
                    if row.get("status", "available") == "available" and MATCH_FIELDS & set(row):
                        touched.append(existing[ref])
                else:
                    row = _clean_listing(it.model_dump())
                    row["ref"] = ref or _new_ref()
                    out = (await ctx.db.table("listings").insert({**row, "created_by": ctx.user["id"], "updated_by": ctx.user["id"]}).execute()).data[0]
                    existing[out["ref"]] = out["id"]; created += 1
                    if out.get("status") == "available":
                        touched.append(out["id"])
            except HTTPException as he:
                errors.append(f"row {i}: {he.detail}")
    except Exception as e:
        raise _http(e)
    forget_vocab(ctx.tid)
    await ctx.audit("listing.bulk_import", "listing", "", {"created": created, "updated": updated, "errors": len(errors)})
    await match_leads_later(ctx.c, ctx.tid, ctx.db, background, touched, "import")
    return {"created": created, "updated": updated, "errors": errors[:50]}


@router.post("/v1/portal/listings/import/xlsx")
async def read_listing_workbook(file: UploadFile = File(...), ctx: Ctx = Depends(user_ctx)):
    """An Excel workbook -> its sheets as rows of text, for the import screen to match columns and preview. Nothing is saved here: the
    rows go back to the browser, and the import itself is the same /listings/bulk call as a CSV (hooze/portal/xlsx.py has the safety rules)."""
    ctx.require("listings.write")
    data = await file.read(XLSX_MAX + 1)
    try:
        sheets = await asyncio.to_thread(read_xlsx, data)        # CPU work off the event loop
    except XlsxError as e:
        raise HTTPException(422, str(e))
    return {"sheets": sheets}


async def _listing_or_404(ctx: Ctx, listing_id: str) -> dict:
    try:
        row = first(await ctx.db.table("listings").select("*").eq("id", listing_id).limit(1).execute())
    except Exception as e:
        raise _http(e)
    if not row:
        raise HTTPException(404, "Listing not found.")
    return row


@router.get("/v1/portal/listings/{listing_id}")
async def get_listing(listing_id: str, ctx: Ctx = Depends(user_ctx)):
    row = await _listing_or_404(ctx, listing_id)
    inspections = (await ctx.db.table("bookings").select("id, status, scheduled_at, contact_id, created_at").eq("listing_id", listing_id).order("created_at", desc=True).limit(20).execute()).data or []
    return {**_listing_view(row, await _users_by_id(ctx.db)), "inspections": inspections}


@router.patch("/v1/portal/listings/{listing_id}")
async def update_listing(listing_id: str, body: dict, background: BackgroundTasks, ctx: Ctx = Depends(user_ctx)):
    ctx.require("listings.write")
    cur = await _listing_or_404(ctx, listing_id)
    try:
        merged = ListingIn(**{**{k: cur.get(k) for k in ListingIn.model_fields if k in cur}, **body})
    except Exception as e:
        raise HTTPException(422, str(e)[:300])
    row = _clean_listing(merged.model_dump())
    row["ref"] = row.get("ref") or cur["ref"]
    if "media" in body:
        row["media"] = _keep_media_origin(row["media"], cur.get("media"))
    else:
        row.pop("media", None)                     # not edited: leave it exactly as stored (website copies, retries, failed records)
    changed = {k: v for k, v in row.items() if cur.get(k) != v}
    if not changed:
        return cur
    changed["updated_by"] = ctx.user["id"]
    if "status" in changed:
        changed["status_changed_at"] = ctx.c.clock().isoformat()
    try:
        out = first(await ctx.db.table("listings").update(changed).eq("id", listing_id).execute())
    except Exception as e:
        if is_unique_violation(e):
            raise HTTPException(409, f"Another listing already uses the reference {row['ref']}.")
        raise _http(e)
    forget_vocab(ctx.tid)
    await ctx.audit("listing.update", "listing", listing_id, {"fields": sorted(k for k in changed if k != "updated_by"), "before_status": cur.get("status"), "after_status": row.get("status")})
    if (out or {}).get("status") == "available" and MATCH_FIELDS & set(changed):
        await match_leads_later(ctx.c, ctx.tid, ctx.db, background, [listing_id], "portal")
    return out


class StatusIn(BaseModel):
    status: Literal["available", "unavailable", "reserved", "sold", "rented", "archived"]
    note: Optional[str] = Field(None, max_length=300)


@router.post("/v1/portal/listings/{listing_id}/status")
async def set_listing_status(listing_id: str, body: StatusIn, background: BackgroundTasks, ctx: Ctx = Depends(user_ctx)):
    """Takes effect for the assistant on the very next customer message (it reads availability live)."""
    ctx.require("listings.status")
    if body.status == "archived":
        ctx.require("listings.write")
    cur = await _listing_or_404(ctx, listing_id)
    if cur["status"] == body.status:
        return cur
    out = first(await ctx.db.table("listings").update({"status": body.status, "status_changed_at": ctx.c.clock().isoformat(), "updated_by": ctx.user["id"]}).eq("id", listing_id).execute())
    await ctx.audit("listing.status", "listing", listing_id, {"from": cur["status"], "to": body.status, "note": body.note})
    if body.status == "available":                  # back on the market: someone may have been waiting for exactly this
        await match_leads_later(ctx.c, ctx.tid, ctx.db, background, [listing_id], "portal")
    if body.status != "available":
        pending = (await ctx.db.table("bookings").select("id").eq("listing_id", listing_id).in_("status", ["pending", "confirmed"]).execute()).data or []
        if pending:
            await notify(ctx.db, kind="listing_unavailable_with_inspections", title=f"{cur['title']} is now {body.status}",
                         body=f"It still has {len(pending)} open inspection(s). Review them in Inspections.", link="/inspections", events=ctx.c.events)
    return out


# ── team-only documents on a listing (audit HZ-023) ──────────────────
# Title deeds, survey plans, IDs: stored in the PRIVATE bucket, never public, never on a customer card, never in the assistant's prompt
# (the assistant reads the listings table; these live in their own table). Opened through a link that works for a few minutes; every
# upload, opening and removal is in the activity log.
DOC_LINK_SECONDS = 600


def _media_or_503(ctx: Ctx):
    if ctx.c.media is None:
        raise HTTPException(503, "File storage isn't set up on this server yet. Ask Hooze to connect it.")
    return ctx.c.media


@router.post("/v1/portal/listings/media")
async def upload_listing_media(file: UploadFile = File(...), ctx: Ctx = Depends(user_ctx)):
    """One photo or MP4 video for a listing, straight from the team's phone or computer. It is checked from its own bytes (not the file
    name), photos are turned upright, shrunk and stripped of their metadata (GPS position, camera), and it is stored in this agency's own
    folder. The PUBLIC link comes back for the edit form to keep: WhatsApp fetches it when the assistant shows the listing.
    A file that is uploaded but never saved on a listing is removed by the media clean-up after its age gate."""
    ctx.require("listings.write")
    media = _media_or_503(ctx)
    s = ctx.c.settings
    cap = max(s.media_max_image_mb, s.media_max_video_mb) * 1024 * 1024
    data = await file.read(cap + 1)                                   # never buffer more than the largest allowed file
    if len(data) > cap:
        raise HTTPException(413, f"That file is larger than {max(s.media_max_image_mb, s.media_max_video_mb)} MB.")
    try:        # a worker thread: resizing a big photo takes a second or two of CPU and must not stall the customer chats
        out = await asyncio.to_thread(process_media, data, max_image_mb=s.media_max_image_mb, max_video_mb=s.media_max_video_mb, max_px=s.media_image_max_px)
    except MediaError as e:
        raise HTTPException(422, str(e))
    if out.kind not in ("image", "video"):
        raise HTTPException(422, "Only photos (JPG, PNG, WebP) and MP4 videos can be shown to customers. Title documents go under Team documents.")
    path = f"{ctx.tid}/{uuid.uuid4().hex}.{out.ext}"
    try:
        url = await media.put(path, out.data, out.content_type)
    except MediaStorageError as e:
        await ctx.c.events.error("MEDIA_UPLOAD_FAILED", tenant_id=ctx.tid, error=str(e)[:200])
        raise HTTPException(502, "Couldn't save the file. Please try again.")
    await ctx.c.events.info("MEDIA_UPLOADED", tenant_id=ctx.tid, kind=out.kind, original_bytes=out.original_bytes, stored_bytes=len(out.data), by="portal")
    return {"url": url, "type": out.kind, "bytes": len(out.data), "original_bytes": out.original_bytes}


@router.get("/v1/portal/listings/{listing_id}/documents")
async def list_listing_documents(listing_id: str, ctx: Ctx = Depends(user_ctx)):
    await _listing_or_404(ctx, listing_id)
    try:
        rows = (await ctx.db.table("listing_documents").select("id, name, content_type, bytes, uploaded_by, created_at").eq("listing_id", listing_id)
                .order("created_at", desc=True).limit(100).execute()).data or []
    except Exception as e:
        raise _http12(e)
    users = await _users_by_id(ctx.db)
    keep = ("id", "name", "content_type", "bytes", "uploaded_by", "created_at")          # never the storage path
    return {"items": [{**{k: r.get(k) for k in keep}, "uploaded_by_name": (users.get(r.get("uploaded_by")) or {}).get("name")} for r in rows]}


@router.post("/v1/portal/listings/{listing_id}/documents")
async def upload_listing_document(listing_id: str, file: UploadFile = File(...), ctx: Ctx = Depends(user_ctx)):
    ctx.require("listings.write")
    await _listing_or_404(ctx, listing_id)
    media = _media_or_503(ctx)
    s = ctx.c.settings
    cap = s.media_max_image_mb * 1024 * 1024
    data = await file.read(cap + 1)
    if len(data) > cap:
        raise HTTPException(413, f"That file is larger than {s.media_max_image_mb} MB.")
    try:
        out = await asyncio.to_thread(process_media, data, max_image_mb=s.media_max_image_mb, max_video_mb=s.media_max_video_mb, max_px=s.media_image_max_px)
    except MediaError as e:
        raise HTTPException(422, str(e))
    if out.kind not in ("document", "image"):
        raise HTTPException(422, "Team documents must be a PDF or a photo (JPG, PNG, WebP).")
    path = f"{ctx.tid}/{uuid.uuid4().hex}.{out.ext}"
    try:
        await media.put(path, out.data, out.content_type, private=True)
    except MediaStorageError as e:
        await ctx.c.events.error("MEDIA_UPLOAD_FAILED", tenant_id=ctx.tid, error=str(e)[:200], private=True)
        raise HTTPException(502, "Couldn't save the file. Please try again.")
    name = re.sub(r"[^\w .()-]", "", (file.filename or "document"))[:120] or "document"
    try:
        row = first(await ctx.db.table("listing_documents").insert({"listing_id": listing_id, "path": path, "name": name, "content_type": out.content_type,
                                                                    "bytes": len(out.data), "uploaded_by": ctx.user["id"]}).execute())
    except Exception as e:
        try:
            await media.delete([path], private=True)          # no row => no orphan file
        except Exception:
            pass
        raise _http12(e)
    await ctx.audit("listing.document_added", "listing", listing_id, {"name": name})
    return {k: row[k] for k in ("id", "name", "content_type", "bytes", "created_at")}


@router.get("/v1/portal/listings/{listing_id}/documents/{doc_id}/link")
async def listing_document_link(listing_id: str, doc_id: str, ctx: Ctx = Depends(user_ctx)):
    await _listing_or_404(ctx, listing_id)
    try:
        doc = first(await ctx.db.table("listing_documents").select("*").eq("id", doc_id).eq("listing_id", listing_id).limit(1).execute())
    except Exception as e:
        raise _http12(e)
    if not doc:
        raise HTTPException(404, "Document not found.")
    try:
        url = await _media_or_503(ctx).signed_url(doc["path"], DOC_LINK_SECONDS)
    except MediaStorageError:
        raise HTTPException(502, "Couldn't open the file right now. Please try again.")
    await ctx.audit("listing.document_opened", "listing", listing_id, {"name": doc["name"]})
    return {"url": url, "expires_in": DOC_LINK_SECONDS}


@router.delete("/v1/portal/listings/{listing_id}/documents/{doc_id}")
async def delete_listing_document(listing_id: str, doc_id: str, ctx: Ctx = Depends(user_ctx)):
    ctx.require("listings.write")
    await _listing_or_404(ctx, listing_id)
    try:
        doc = first(await ctx.db.table("listing_documents").select("*").eq("id", doc_id).eq("listing_id", listing_id).limit(1).execute())
    except Exception as e:
        raise _http12(e)
    if not doc:
        raise HTTPException(404, "Document not found.")
    try:
        await _media_or_503(ctx).delete([doc["path"]], private=True)
    except MediaStorageError:
        raise HTTPException(502, "Couldn't remove the file right now. Nothing was changed. Please try again.")
    await ctx.db.table("listing_documents").delete().eq("id", doc_id).execute()
    await ctx.audit("listing.document_removed", "listing", listing_id, {"name": doc["name"]})
    return {"deleted": True}


# ════════════════════════════ leads ════════════════════════════
@router.get("/v1/portal/leads")
async def list_leads(ctx: Ctx = Depends(user_ctx), stage: Optional[str] = None, assigned: Optional[str] = None, priority: Optional[str] = None,
                     page: int = 1, page_size: int = 25):
    try:
        q = ctx.db.table("leads").select("*", count="exact")
        if stage == "open":
            q = q.in_("stage", [s for s in STAGES if s not in CLOSED])
        elif stage and stage != "all":
            q = q.eq("stage", stage)
        if assigned == "me":
            q = q.eq("assigned_user_id", ctx.user["id"])
        elif assigned == "unassigned":
            q = q.is_("assigned_user_id", "null")
        elif assigned:
            q = q.eq("assigned_user_id", assigned)
        if priority:
            q = q.eq("priority", priority)
        rows, total = await _page(q.order("last_activity_at", desc=True), page, page_size)
        users = await _users_by_id(ctx.db)
    except Exception as e:
        raise _http(e)
    contacts = await _contacts(ctx.db, [r["contact_id"] for r in rows])
    return {"items": [{**r, "contact": contacts.get(r["contact_id"]), "assignee": users.get(r.get("assigned_user_id"), {}).get("name")} for r in rows], "total": total, "page": page}


async def _lead_or_404(ctx: Ctx, lead_id: str) -> dict:
    try:
        row = first(await ctx.db.table("leads").select("*").eq("id", lead_id).limit(1).execute())
    except Exception as e:
        raise _http(e)
    if not row:
        raise HTTPException(404, "Lead not found.")
    return row


@router.get("/v1/portal/leads/{lead_id}")
async def get_lead(lead_id: str, ctx: Ctx = Depends(user_ctx)):
    lead = await _lead_or_404(ctx, lead_id)
    contact_row = first(await ctx.db.table("contacts").select("*").eq("id", lead["contact_id"]).limit(1).execute()) or {}
    events = (await ctx.db.table("lead_events").select("*").eq("lead_id", lead_id).order("created_at", desc=True).limit(100).execute()).data or []
    bookings = (await ctx.db.table("bookings").select("*").eq("contact_id", lead["contact_id"]).order("created_at", desc=True).limit(20).execute()).data or []
    mem = ((contact_row.get("attributes") or {}).get("listing_mem") or {})
    shown_ids = list(dict.fromkeys([*(e["data"].get("listing_id") for e in events if e["kind"] == "listing_shown"), *(mem.get("shown") or [])]))
    shown_ids = [i for i in shown_ids if i]
    shown = ((await ctx.db.table("listings").select("id, ref, title, status, price_minor, price_period, location").in_("id", shown_ids).execute()).data or []) if shown_ids else []
    users = await _users_by_id(ctx.db)
    conv = first(await ctx.db.table("conversations").select("id, status, state, last_inbound_at").eq("contact_id", lead["contact_id"]).order("updated_at", desc=True).limit(1).execute())
    return {"lead": {**lead, "assignee": users.get(lead.get("assigned_user_id"), {}).get("name")},
            "contact": {"id": contact_row.get("id"), "phone": contact_row.get("phone"), "name": contact_row.get("display_name"), "ai_paused": contact_row.get("ai_paused")},
            "events": [{**e, "actor_name": users.get(e.get("actor_id"), {}).get("name") if e.get("actor_type") == "user" else None} for e in events],
            "bookings": bookings, "listings_shown": shown, "rejected_listing_ids": mem.get("rejected") or [], "conversation": conv}


class LeadPatch(BaseModel):
    stage: Optional[Literal["new", "qualified", "matched", "engaged", "booking_requested", "booking_scheduled", "negotiation", "won", "lost"]] = None
    priority: Optional[Literal["low", "normal", "high", "urgent"]] = None
    assigned_user_id: Optional[str] = None
    unassign: bool = False
    next_follow_up_at: Optional[datetime] = None
    clear_follow_up: bool = False
    lost_reason: Optional[str] = Field(None, max_length=300)


@router.patch("/v1/portal/leads/{lead_id}")
async def update_lead(lead_id: str, body: LeadPatch, ctx: Ctx = Depends(user_ctx)):
    ctx.require("leads.write")
    lead = await _lead_or_404(ctx, lead_id)
    if not perms.owns_or_unassigned(ctx.user, lead):
        raise HTTPException(403, "This lead is assigned to someone else. Ask an administrator to reassign it.")
    patch: dict = {}
    if body.assigned_user_id or body.unassign:
        target = None if body.unassign else body.assigned_user_id
        if target != ctx.user["id"] or lead.get("assigned_user_id"):
            ctx.require("leads.assign")                    # agents may only CLAIM an unassigned lead for themselves
        if target:
            u = first(await ctx.db.table("agency_users").select("id, name, is_active, role").eq("id", target).limit(1).execute())
            if not u or not u.get("is_active") or u.get("role") == "viewer":
                raise HTTPException(422, "Choose an active team member who can work leads.")
        patch["assigned_user_id"] = target
    if body.stage and body.stage != lead.get("stage"):
        patch |= {"stage": body.stage, "stage_source": "manual"}
        if body.stage == "lost":
            patch["lost_reason"] = (body.lost_reason or "").strip() or None
    if body.priority:
        patch["priority"] = body.priority
    if body.next_follow_up_at:
        patch["next_follow_up_at"] = body.next_follow_up_at.isoformat()
    if body.clear_follow_up:
        patch["next_follow_up_at"] = None
    if not patch:
        return lead
    try:
        out = first(await ctx.db.table("leads").update(patch).eq("id", lead_id).execute())
    except Exception as e:
        if not is_unique_violation(e):
            raise
        raise HTTPException(409, "This customer already has an open lead. Work that one, or close it before reopening this one.")
    for k, kind in (("stage", "stage"), ("assigned_user_id", "assigned"), ("priority", "priority"), ("next_follow_up_at", "follow_up")):
        if k in patch and patch[k] != lead.get(k):
            await lead_event(ctx.db, lead_id, kind, actor_type="user", actor_id=ctx.user["id"], data={"from": lead.get(k), "to": patch[k]})
    if patch.get("assigned_user_id") and patch["assigned_user_id"] != ctx.user["id"]:
        await notify(ctx.db, kind="lead_assigned", title=f"A lead was assigned to you by {ctx.user.get('name') or ctx.user['email']}",
                     body=lead.get("summary") or "", link=f"/leads/{lead_id}", user_id=patch["assigned_user_id"], events=ctx.c.events)
    await ctx.audit("lead.update", "lead", lead_id, {k: patch[k] for k in patch})
    return out


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@router.post("/v1/portal/leads/{lead_id}/notes")
async def add_note(lead_id: str, body: NoteIn, ctx: Ctx = Depends(user_ctx)):
    ctx.require("leads.write")
    await _lead_or_404(ctx, lead_id)
    await lead_event(ctx.db, lead_id, "note", actor_type="user", actor_id=ctx.user["id"], data={"text": body.text.strip()})
    await ctx.audit("lead.note", "lead", lead_id)
    return {"ok": True}


# ════════════════════════════ inspections ════════════════════════════
async def _booking_cap(ctx: Ctx):
    cfg = await ctx.c.configs.load_active(ctx.tid)
    if not cfg or "booking" not in cfg.capabilities:
        raise HTTPException(409, "Inspections are not switched on for this agency.")
    _, caps = build_tenant_runtime(pdb=ctx.c.pdb, adapters=ctx.c.adapters, events=ctx.c.events, llm=ctx.c.llm, cfg=cfg, tenant_id=ctx.tid, clock=ctx.c.clock)
    return caps["booking"]


@router.get("/v1/portal/inspections")
async def list_inspections(ctx: Ctx = Depends(user_ctx), view: str = "upcoming", page: int = 1, page_size: int = 50, mine: bool = False):
    now = ctx.c.clock().isoformat()
    q = ctx.db.table("bookings").select("*", count="exact")
    if view == "pending":
        q = q.eq("status", "pending").order("created_at", desc=True)
    elif view == "upcoming":
        q = q.eq("status", "confirmed").gte("scheduled_at", now).order("scheduled_at")
    elif view == "past":
        q = q.in_("status", ["completed", "no_show", "confirmed"]).lt("scheduled_at", now).order("scheduled_at", desc=True)
    elif view == "cancelled":
        q = q.in_("status", ["cancelled", "declined"]).order("updated_at", desc=True)
    else:
        q = q.order("created_at", desc=True)
    if mine:
        q = q.eq("assigned_user_id", ctx.user["id"])
    try:
        rows, total = await _page(q, page, page_size)
    except Exception as e:
        raise _http(e)
    return {"items": await _with_people(ctx, rows), "total": total}


async def _with_people(ctx: Ctx, rows: list[dict]) -> list[dict]:
    """Inspections as the portal shows them: with the customer, the listing (title, area, status) and who is attending."""
    try:
        users = await _users_by_id(ctx.db)
        lids = sorted({r["listing_id"] for r in rows if r.get("listing_id")})
        listings = {r["id"]: r for r in ((await ctx.db.table("listings").select("id, ref, title, location, status").in_("id", lids).execute()).data or [])} if lids else {}
    except Exception as e:
        raise _http(e)
    contacts = await _contacts(ctx.db, [r["contact_id"] for r in rows])
    return [{**r, "contact": contacts.get(r["contact_id"]), "listing": listings.get(r.get("listing_id")),
             "assignee": users.get(r.get("assigned_user_id"), {}).get("name")} for r in rows]


CALENDAR_MAX_DAYS = 45            # a month grid with the days of the weeks around it
CALENDAR_MAX_ROWS = 1000


def _instant(v: str) -> datetime:
    d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@router.get("/v1/portal/inspections/calendar")
async def inspections_calendar(start: str, end: str, ctx: Ctx = Depends(user_ctx), mine: bool = False):
    """Everything with a date between `start` and `end`: confirmed, done and no-show inspections on their date, and requests still waiting
    on the date the customer suggested (marked, so they are never mistaken for a confirmed visit). Cancelled and declined ones are left off."""
    try:
        a, b = _instant(start), _instant(end)
    except ValueError:
        raise HTTPException(422, "start and end must be dates and times (ISO-8601).")
    if b <= a or b - a > timedelta(days=CALENDAR_MAX_DAYS):
        raise HTTPException(422, f"Ask for at most {CALENDAR_MAX_DAYS} days at a time.")
    lo, hi = a.isoformat(), b.isoformat()
    booked = ctx.db.table("bookings").select("*").in_("status", ["confirmed", "completed", "no_show"]).gte("scheduled_at", lo).lt("scheduled_at", hi)
    asked = ctx.db.table("bookings").select("*").eq("status", "pending").gte("suggested_at", lo).lt("suggested_at", hi)
    if mine:
        booked, asked = booked.eq("assigned_user_id", ctx.user["id"]), asked.eq("assigned_user_id", ctx.user["id"])
    try:
        rows = (await booked.order("scheduled_at").limit(CALENDAR_MAX_ROWS + 1).execute()).data or []
        rows += (await asked.order("suggested_at").limit(CALENDAR_MAX_ROWS + 1).execute()).data or []
    except Exception as e:
        raise _http(e)
    truncated = len(rows) > CALENDAR_MAX_ROWS
    rows = sorted(rows, key=lambda r: str(r.get("scheduled_at") or r.get("suggested_at")))[:CALENDAR_MAX_ROWS]
    return {"items": await _with_people(ctx, rows), "truncated": truncated, "start": lo, "end": hi}


class ScheduleIn(BaseModel):
    scheduled_at: str = Field(max_length=40)
    duration_minutes: int = Field(60, ge=15, le=480)
    assigned_user_id: Optional[str] = None
    notes: Optional[str] = Field(None, max_length=1000)
    ignore_hours: bool = False


async def _booking_or_404(ctx: Ctx, booking_id: str) -> dict:
    row = first(await ctx.db.table("bookings").select("*").eq("id", booking_id).limit(1).execute())
    if not row:
        raise HTTPException(404, "Inspection not found.")
    return row


async def _schedule(ctx: Ctx, booking_id: str, body: ScheduleIn, reschedule: bool) -> dict:
    ctx.require("inspections.write")
    cur = await _booking_or_404(ctx, booking_id)
    if not perms.owns_or_unassigned(ctx.user, cur):
        raise HTTPException(403, "This inspection is assigned to someone else.")
    assignee = body.assigned_user_id or cur.get("assigned_user_id") or (ctx.user["id"] if ctx.role == "agent" else None)
    if assignee and assignee != cur.get("assigned_user_id") and assignee != ctx.user["id"]:
        ctx.require("leads.assign")
    if assignee:
        u = first(await ctx.db.table("agency_users").select("id, is_active, is_available, role").eq("id", assignee).limit(1).execute())
        if not u or not u.get("is_active") or u.get("role") == "viewer":
            raise HTTPException(422, "Choose an active team member to attend.")
    if body.ignore_hours:
        ctx.require("settings.write")
    cap = await _booking_cap(ctx)
    try:
        row = await cap.schedule(booking_id, body.scheduled_at, body.duration_minutes, assignee, body.notes, reschedule=reschedule, check_hours=not body.ignore_hours,
                                 actor_type="user", actor_id=ctx.user["id"])     # it also moves the lead to "scheduled"
    except ValueError:
        raise HTTPException(422, "scheduled_at must be a date and time (ISO-8601).")
    except BookingConflict as e:
        raise HTTPException(409, str(e))
    except BookingNotAllowed as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        raise _http(e)
    if not row:
        raise HTTPException(409, "This inspection was already handled by someone else. Refresh to see its current state.")
    if assignee and assignee != ctx.user["id"]:
        await notify(ctx.db, kind="inspection_assigned", title=f"Inspection {'rescheduled' if reschedule else 'assigned to you'}: {row['subject']}",
                     body=body.scheduled_at, link="/inspections", user_id=assignee, events=ctx.c.events)
    await ctx.audit("inspection.reschedule" if reschedule else "inspection.confirm", "booking", booking_id,
                    {"scheduled_at": row.get("scheduled_at"), "assigned_user_id": assignee, "previous": cur.get("scheduled_at")})
    return row


@router.post("/v1/portal/inspections/{booking_id}/confirm")
async def confirm_inspection(booking_id: str, body: ScheduleIn, ctx: Ctx = Depends(user_ctx)):
    return await _schedule(ctx, booking_id, body, reschedule=False)


@router.post("/v1/portal/inspections/{booking_id}/reschedule")
async def reschedule_inspection(booking_id: str, body: ScheduleIn, ctx: Ctx = Depends(user_ctx)):
    return await _schedule(ctx, booking_id, body, reschedule=True)


class ReasonIn(BaseModel):
    reason: Optional[str] = Field(None, max_length=300)
    notify_customer: bool = True


@router.post("/v1/portal/inspections/{booking_id}/{action}")
async def inspection_status(booking_id: str, action: str, ctx: Ctx = Depends(user_ctx), body: Optional[ReasonIn] = None):
    status = {"decline": "declined", "cancel": "cancelled", "complete": "completed", "no-show": "no_show"}.get(action)
    if not status:
        raise HTTPException(404, "not found")
    ctx.require("inspections.write")
    cur = await _booking_or_404(ctx, booking_id)
    if not perms.owns_or_unassigned(ctx.user, cur):
        raise HTTPException(403, "This inspection is assigned to someone else.")
    cap = await _booking_cap(ctx)
    body = body or ReasonIn()
    row = await cap.set_status(booking_id, status, reason=body.reason, tell_customer=body.notify_customer)
    if not row:
        raise HTTPException(409, f"An inspection that is {cur['status']} can't be marked {status.replace('_', ' ')}.")
    await ctx.audit(f"inspection.{status}", "booking", booking_id, {"reason": body.reason, "from": cur["status"]})
    return row


# ════════════════════════════ conversations ════════════════════════════
@router.get("/v1/portal/conversations")
async def list_conversations(ctx: Ctx = Depends(user_ctx), status: Optional[str] = None, page: int = 1, page_size: int = 30):
    q = ctx.db.table("conversations").select("*", count="exact")
    if status:
        q = q.eq("status", status)
    rows, total = await _page(q.order("updated_at", desc=True), page, page_size)
    contacts = await _contacts(ctx.db, [r["contact_id"] for r in rows])
    return {"items": [{**r, "contact": contacts.get(r["contact_id"])} for r in rows], "total": total}


async def _conv_or_404(ctx: Ctx, conversation_id: str) -> dict:
    conv = first(await ctx.db.table("conversations").select("*").eq("id", conversation_id).limit(1).execute())
    if not conv:
        raise HTTPException(404, "Conversation not found.")
    return conv


@router.get("/v1/portal/conversations/{conversation_id}/messages")
async def conversation_messages(conversation_id: str, ctx: Ctx = Depends(user_ctx), limit: int = 200):
    conv = await _conv_or_404(ctx, conversation_id)
    rows = (await ctx.db.table("messages").select("id, direction, sender_type, content, content_type, created_at").eq("conversation_id", conversation_id)
            .order("created_at", desc=True).limit(min(max(limit, 1), 500)).execute()).data or []
    contact = (await _contacts(ctx.db, [conv["contact_id"]])).get(conv["contact_id"])
    lead = None
    try:
        found = await lead_for_contact(ctx.db, conv["contact_id"])
        lead = {k: found.get(k) for k in ("id", "stage", "priority", "summary")} if found else None
    except Exception:
        pass
    return {"conversation": conv, "contact": contact, "lead": lead, "messages": list(reversed(rows))}


class SendIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@router.post("/v1/portal/conversations/{conversation_id}/send")
async def send_message(conversation_id: str, body: SendIn, ctx: Ctx = Depends(user_ctx)):
    """A team member replies from the agency's WhatsApp. The assistant is paused for this chat so it can't talk over them."""
    ctx.require("conversations.reply")
    c = ctx.c
    conv = await _conv_or_404(ctx, conversation_id)
    contact = first(await ctx.db.table("contacts").select("*").eq("id", conv["contact_id"]).limit(1).execute())
    ch = first(await c.pdb.table("channels").select("*").eq("id", conv["channel_id"]).eq("tenant_id", ctx.tid).limit(1).execute())
    if not (contact and ch):
        raise HTTPException(404, "Conversation not found.")
    try:
        await c.adapters.for_channel(ch).send_text(contact["phone"], body.text.strip(), typing_delay=0.0)
    except Exception as e:
        raise HTTPException(502, f"WhatsApp didn't accept the message: {str(e)[:160]}")
    store = ConversationStore(ctx.db, c.clock)
    try:
        await store.record_outbound(conversation_id, body.text.strip(), "human")
        await store.set_contact(contact["id"], ai_paused=True)
        await store.set_conversation(conversation_id, status="handoff")
    except Exception as e:
        await c.events.warn("HUMAN_SEND_RECORD_FAILED", tenant_id=ctx.tid, error=str(e)[:160])
    await ctx.audit("conversation.reply", "conversation", conversation_id)
    return {"sent": True, "assistant_paused": True}


@router.post("/v1/portal/conversations/{conversation_id}/assistant/{action}")
async def toggle_assistant(conversation_id: str, action: str, ctx: Ctx = Depends(user_ctx)):
    if action not in ("pause", "resume"):
        raise HTTPException(404, "not found")
    ctx.require("conversations.control")
    conv = await _conv_or_404(ctx, conversation_id)
    who = ctx.user.get("name") or ctx.user["email"]
    await set_ai_paused(ctx.db, conv["contact_id"], action == "pause", conversation_id=conversation_id,
                        note=f"{who} took over this chat." if action == "pause" else f"{who} handed the chat back to the assistant.")
    await ctx.audit(f"conversation.assistant_{action}", "conversation", conversation_id)
    return {"status": "handoff" if action == "pause" else "active"}


# ════════════════════════════ team (agents) ════════════════════════════
class AgentIn(BaseModel):
    email: str = Field(max_length=320)
    name: str = Field(min_length=1, max_length=120)
    role: Literal["owner", "admin", "agent", "viewer"] = "agent"
    phone: Optional[str] = Field(None, max_length=30)


class AgentPatch(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    phone: Optional[str] = Field(None, max_length=30)
    role: Optional[Literal["owner", "admin", "agent", "viewer"]] = None
    is_active: Optional[bool] = None
    is_available: Optional[bool] = None


async def create_user(c, db, tenant_id: str, body: AgentIn, created_by: str) -> tuple[dict, str]:
    email = normalize_email(body.email)
    try:
        user = (await db.table("agency_users").insert({"email": email, "name": body.name.strip(), "role": body.role, "phone": (body.phone or "").strip() or None,
                                                       "is_active": True, "is_available": True, "onboarding": {}, "notification_prefs": {}}).execute()).data[0]
    except Exception as e:
        if is_unique_violation(e):
            raise HTTPException(409, "That e-mail address already has a Hooze account.")
        raise _http(e)
    token = await PortalAuth(c.pdb, c.clock).issue_token(user, "invite", created_by)
    return user, token


@router.get("/v1/portal/agents")
async def list_agents(ctx: Ctx = Depends(user_ctx)):
    rows = (await ctx.db.table("agency_users").select("*").order("created_at").execute()).data or []
    leads = (await ctx.db.table("leads").select("assigned_user_id, stage").execute()).data or []
    now = ctx.c.clock().isoformat()
    upcoming = (await ctx.db.table("bookings").select("assigned_user_id").eq("status", "confirmed").gte("scheduled_at", now).execute()).data or []
    return {"items": [{**public_user(u), "open_leads": sum(1 for l in leads if l.get("assigned_user_id") == u["id"] and l["stage"] not in CLOSED),
                       "upcoming_inspections": sum(1 for b in upcoming if b.get("assigned_user_id") == u["id"])} for u in rows]}


@router.post("/v1/portal/agents")
async def invite_agent(body: AgentIn, ctx: Ctx = Depends(user_ctx)):
    ctx.require("users.manage")
    if not perms.can_manage_user(ctx.role, "agent", body.role):
        raise HTTPException(403, "Only an owner can add another owner.")
    try:
        user, token = await create_user(ctx.c, ctx.db, ctx.tid, body, ctx.user["id"])
    except AuthError as e:
        raise HTTPException(e.status, str(e))
    await ctx.audit("user.invite", "agency_user", user["id"], {"email": user["email"], "role": user["role"]})
    return {"user": public_user(user), "invite_path": f"/accept-invite#token={token}", "expires_in_days": 7}


async def _active_owners(db) -> int:
    rows = (await db.table("agency_users").select("id, role, is_active").execute()).data or []
    return sum(1 for r in rows if r["role"] == "owner" and r.get("is_active"))


@router.patch("/v1/portal/agents/{user_id}")
async def update_agent(user_id: str, body: AgentPatch, ctx: Ctx = Depends(user_ctx)):
    ctx.require("users.manage")
    target = first(await ctx.db.table("agency_users").select("*").eq("id", user_id).limit(1).execute())
    if not target:
        raise HTTPException(404, "Team member not found.")
    if not perms.can_manage_user(ctx.role, target["role"], body.role):
        raise HTTPException(403, "Only an owner can change an owner.")
    if user_id == ctx.user["id"] and (body.role not in (None, target["role"]) or body.is_active is False):
        raise HTTPException(422, "You can't change your own role or deactivate yourself. Ask another owner.")
    patch = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    losing_owner = target["role"] == "owner" and target.get("is_active") and ((patch.get("role") not in (None, "owner")) or patch.get("is_active") is False)
    if losing_owner and await _active_owners(ctx.db) <= 1:
        raise HTTPException(422, "An agency must keep at least one active owner.")
    if not patch:
        return {"user": public_user(target)}
    out = first(await ctx.db.table("agency_users").update(patch).eq("id", user_id).execute())
    if patch.get("is_active") is False or ("role" in patch and patch["role"] != target["role"]):
        await PortalAuth(ctx.c.pdb, ctx.c.clock).revoke_all(user_id)       # a demoted / removed person's open sessions end now
    await ctx.audit("user.update", "agency_user", user_id, {k: patch[k] for k in patch})
    return {"user": public_user(out)}


@router.post("/v1/portal/agents/{user_id}/{kind}-link")
async def agent_link(user_id: str, kind: str, ctx: Ctx = Depends(user_ctx)):
    """A fresh one-time invite link (not yet accepted) or password-reset link. The token is shown ONCE, to the person who asked for it."""
    if kind not in ("invite", "reset"):
        raise HTTPException(404, "not found")
    ctx.require("users.manage")
    target = first(await ctx.db.table("agency_users").select("*").eq("id", user_id).limit(1).execute())
    if not target or not target.get("is_active"):
        raise HTTPException(404, "Active team member not found.")
    if not perms.can_manage_user(ctx.role, target["role"]):
        raise HTTPException(403, "Only an owner can do this for an owner.")
    if kind == "invite" and target.get("password_hash"):
        raise HTTPException(409, "They have already accepted their invite. Send a password reset link instead.")
    token = await PortalAuth(ctx.c.pdb, ctx.c.clock).issue_token(target, kind, ctx.user["id"])
    await ctx.audit(f"user.{kind}_link", "agency_user", user_id)
    return {"path": f"/{'accept-invite' if kind == 'invite' else 'reset-password'}#token={token}", "expires": "7 days" if kind == "invite" else "2 hours"}


# ════════════════════════════ settings / availability ════════════════════════════
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Holiday(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    label: str = Field("", max_length=80)


class Closure(BaseModel):
    from_: str = Field(alias="from", pattern=r"^\d{4}-\d{2}-\d{2}")
    to: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}")
    message: str = Field("", max_length=300)


class SettingsIn(BaseModel):
    inspection_hours: dict[str, Optional[list[str]]] = Field(default_factory=dict)
    slot_minutes: int = Field(60, ge=15, le=240)
    holidays: list[Holiday] = Field(default_factory=list, max_length=100)
    closure: Optional[Closure] = None
    escalation: dict[str, Any] = Field(default_factory=dict)
    auto_assign: bool = False
    handback_hours: int = Field(24, ge=0, le=720)                # the assistant answers again after this long without a team reply; 0 = never
    reply_target_minutes: int = Field(DEFAULT_REPLY_TARGET_MINUTES, ge=0, le=1440)   # tell the team when a taken-over chat waits longer; 0 = off


@router.get("/v1/portal/settings")
async def get_settings(ctx: Ctx = Depends(user_ctx)):
    try:
        row = first(await ctx.db.table("agency_settings").select("*").limit(1).execute())
    except Exception as e:
        raise _http(e)
    cfg = await ctx.c.configs.load_active(ctx.tid)
    hb = ((row or {}).get("escalation") or {}).get("handback_hours")
    return {"settings": row or {"inspection_hours": {}, "slot_minutes": 60, "holidays": [], "closure": None, "escalation": {}, "auto_assign": False},
            "handback_hours": int(hb) if hb is not None else int(DEFAULT_HANDBACK_HOURS), "reply_target_minutes": target_of(row),
            "business_hours": dict(cfg.hours) if cfg else {}, "assistant_mode": cfg.mode if cfg else None,
            "staff_alert_numbers": len(cfg.staff_numbers) if cfg else 0}


@router.put("/v1/portal/settings")
async def save_settings(body: SettingsIn, ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    for day, win in body.inspection_hours.items():
        if day != "default" and day not in {str(i) for i in range(7)}:
            raise HTTPException(422, f"Unknown day '{day}'. Use 0 (Monday) to 6 (Sunday) or 'default'.")
        if win is not None and (len(win) != 2 or not all(_HHMM.match(x) for x in win) or win[0] >= win[1]):
            raise HTTPException(422, "Each day needs an opening and a closing time like 09:00 and 17:00, opening first.")
    if body.closure and body.closure.from_[:10] > body.closure.to[:10]:
        raise HTTPException(422, "A closure must end on or after the day it starts.")
    esc: dict = {k: str(v).strip()[:120] for k, v in body.escalation.items() if k in ("name", "phone", "email") and str(v).strip()}
    if 0 < body.reply_target_minutes < MIN_TARGET:
        raise HTTPException(422, f"The reply target must be at least {MIN_TARGET} minutes (or off).")
    esc["handback_hours"] = body.handback_hours                  # stored with the hand-off contact: no schema change needed
    esc["reply_target_minutes"] = body.reply_target_minutes
    row = {"inspection_hours": body.inspection_hours, "slot_minutes": body.slot_minutes, "holidays": [h.model_dump() for h in body.holidays],
           "closure": body.closure.model_dump(by_alias=True) if body.closure else None, "escalation": esc, "auto_assign": body.auto_assign,
           "updated_at": ctx.c.clock().isoformat()}
    try:
        if first(await ctx.db.table("agency_settings").select("tenant_id").limit(1).execute()):
            await ctx.db.table("agency_settings").update(row).execute()
        else:
            await ctx.db.table("agency_settings").insert(row).execute()
    except Exception as e:
        raise _http(e)
    await ctx.audit("settings.update", "agency_settings", ctx.tid, {"fields": sorted(row)})
    return {"settings": row}


# ════════════════════════════ WhatsApp connection ════════════════════════════
# A phone that was logged out, reset or replaced drops the WhatsApp link, and the assistant goes silent. The agency's owner or admin can
# see that here and re-link the number by scanning a QR code with the business phone, without waiting for Hooze support. Only the
# connection is exposed: never the Evolution server address, the instance key or the webhook secret. Asking for a QR code never logs the
# current session out (Evolution's connect call returns "open" for a linked number). Every reconnect attempt is in the activity log.
_STATE_WORDS = {"CONNECTED": "connected", "CONNECTING": "connecting", "DISCONNECTED": "disconnected"}


async def _agency_channels(ctx: Ctx) -> list[dict]:
    return (await ctx.c.pdb.table("channels").select("*").eq("tenant_id", ctx.tid).neq("status", "disabled").order("created_at").execute()).data or []


async def _agency_channel(ctx: Ctx, channel_id: str) -> dict:
    ch = next((x for x in await _agency_channels(ctx) if x["id"] == channel_id), None)
    if not ch:
        raise HTTPException(404, "WhatsApp number not found.")
    return ch


async def _state(ctx: Ctx, ch: dict) -> str:
    try:
        return _STATE_WORDS.get(await asyncio.wait_for(ctx.c.adapters.for_channel(ch).connection_status(), 6.0), "unknown")
    except Exception:
        return "unknown"


@router.get("/v1/portal/whatsapp")
async def whatsapp_status(ctx: Ctx = Depends(user_ctx)):
    ctx.require("settings.write")
    chans = await _agency_channels(ctx)
    states = await asyncio.gather(*(_state(ctx, ch) for ch in chans))
    return {"numbers": [{"id": ch["id"], "label": f"WhatsApp number {i}" if len(chans) > 1 else "Your WhatsApp number", "connection": st,
                         "added_at": ch.get("created_at")} for i, (ch, st) in enumerate(zip(chans, states), 1)]}


async def _qr(ctx: Ctx, ch: dict) -> dict:
    try:
        r = await asyncio.wait_for(ctx.c.adapters.for_channel(ch).fetch_qr(), 20.0)
    except Exception:
        raise HTTPException(502, "WhatsApp didn't send a QR code just now. Wait a few seconds and try again; if it keeps failing, contact Hooze support.")
    return {"connected": bool(r.get("connected")), "qr_base64": r.get("qr_base64"), "pairing_code": r.get("pairing_code")}


@router.post("/v1/portal/whatsapp/{channel_id}/reconnect")
async def whatsapp_reconnect(channel_id: str, ctx: Ctx = Depends(user_ctx)):
    """Start re-linking: the first QR code (or "already connected"). Logged."""
    ctx.require("settings.write")
    ch = await _agency_channel(ctx, channel_id)
    out = await _qr(ctx, ch)
    await ctx.audit("whatsapp.reconnect_started", "channel", channel_id, {"already_connected": out["connected"]})
    return out


@router.get("/v1/portal/whatsapp/{channel_id}/qr")
async def whatsapp_qr(channel_id: str, ctx: Ctx = Depends(user_ctx)):
    """A fresh QR code while the screen is open (WhatsApp's codes expire in about 20 seconds), until the phone has scanned it."""
    ctx.require("settings.write")
    return await _qr(ctx, await _agency_channel(ctx, channel_id))


# ════════════════════════════ notifications + audit ════════════════════════════
@router.get("/v1/portal/notifications")
async def list_notifications(ctx: Ctx = Depends(user_ctx), unread: bool = False, limit: int = 50):
    try:
        rows = (await ctx.db.table("notifications").select("*").order("created_at", desc=True).limit(300).execute()).data or []
    except Exception as e:
        raise _http(e)
    muted = set(((ctx.user.get("notification_prefs") or {}).get("muted")) or [])
    uid = ctx.user["id"]
    mine = [{**r, "read": uid in (r.get("read_by") or [])} for r in rows if r.get("user_id") in (None, uid) and r["kind"] not in muted]
    if unread:
        mine = [r for r in mine if not r["read"]]
    return {"items": mine[: min(max(limit, 1), 200)], "unread": sum(1 for r in mine if not r["read"])}


@router.post("/v1/portal/notifications/{notification_id}/read")
async def read_notification(notification_id: str, ctx: Ctx = Depends(user_ctx)):
    rows = [notification_id] if notification_id != "all" else [r["id"] for r in (await ctx.db.table("notifications").select("id, user_id, read_by").order("created_at", desc=True).limit(300).execute()).data or []
                                                                 if r.get("user_id") in (None, ctx.user["id"]) and ctx.user["id"] not in (r.get("read_by") or [])]
    for nid in rows:
        r = first(await ctx.db.table("notifications").select("id, user_id, read_by").eq("id", nid).limit(1).execute())
        if r and r.get("user_id") in (None, ctx.user["id"]) and ctx.user["id"] not in (r.get("read_by") or []):
            await ctx.db.table("notifications").update({"read_by": [*(r.get("read_by") or []), ctx.user["id"]]}).eq("id", nid).execute()
    return {"ok": True, "marked": len(rows)}


@router.get("/v1/portal/audit")
async def audit_log(ctx: Ctx = Depends(user_ctx), limit: int = 100):
    ctx.require("audit.read")
    rows = (await ctx.db.table("audit_log").select("*").order("created_at", desc=True).limit(min(max(limit, 1), 500)).execute()).data or []
    users = await _users_by_id(ctx.db)
    return {"items": [{**r, "actor_name": users.get(r.get("actor_id"), {}).get("name") if r.get("actor_type") == "user" else r.get("actor_type")} for r in rows]}


# ════════════════════════════ platform: create agencies' accounts ════════════════════════════
@router.get("/v1/platform/tenants/{tenant_id}/users", dependencies=[Depends(require_platform)])
async def platform_list_users(tenant_id: str, request: Request):
    c = get_container(request)
    try:
        rows = (await c.pdb.for_tenant(tenant_id).table("agency_users").select("*").order("created_at").execute()).data or []
    except Exception as e:
        raise _http(e)
    return {"items": [public_user(u) for u in rows]}


@router.post("/v1/platform/tenants/{tenant_id}/users", dependencies=[Depends(require_platform)])
async def platform_create_user(tenant_id: str, body: AgentIn, request: Request):
    """Create an agency's first owner (or any staff account) and get their one-time invite link."""
    c = get_container(request)
    if not first(await c.pdb.table("tenants").select("id").eq("id", tenant_id).limit(1).execute()):
        raise HTTPException(404, "tenant not found")
    try:
        user, token = await create_user(c, c.pdb.for_tenant(tenant_id), tenant_id, body, "platform")
    except AuthError as e:
        raise HTTPException(e.status, str(e))
    await audit(c.pdb.for_tenant(tenant_id), actor_type="platform", actor_id="platform", action="user.invite", entity_type="agency_user", entity_id=user["id"],
                data={"email": user["email"], "role": user["role"]}, events=c.events)
    return {"user": public_user(user), "invite_path": f"/accept-invite#token={token}", "expires_in_days": 7}


@router.post("/v1/platform/tenants/{tenant_id}/users/{user_id}/{kind}-link", dependencies=[Depends(require_platform)])
async def platform_user_link(tenant_id: str, user_id: str, kind: str, request: Request):
    if kind not in ("invite", "reset"):
        raise HTTPException(404, "not found")
    c = get_container(request)
    user = first(await c.pdb.for_tenant(tenant_id).table("agency_users").select("*").eq("id", user_id).limit(1).execute())
    if not user:
        raise HTTPException(404, "user not found")
    token = await PortalAuth(c.pdb, c.clock).issue_token(user, kind, "platform")
    await audit(c.pdb.for_tenant(tenant_id), actor_type="platform", actor_id="platform", action=f"user.{kind}_link", entity_type="agency_user", entity_id=user_id, events=c.events)
    return {"path": f"/{'accept-invite' if kind == 'invite' else 'reset-password'}#token={token}"}


class EnableListingsIn(BaseModel):
    preset: Literal["real_estate"] = "real_estate"
    import_offerings: bool = True


@router.post("/v1/platform/tenants/{tenant_id}/listings/enable", dependencies=[Depends(require_platform)])
async def platform_enable_listings(tenant_id: str, body: EnableListingsIn, request: Request):
    """Move a consult-and-book client's inventory from the configuration document into the listings table (the portal's Properties page).
    1) copies every offering into `listings` (by a stable ref; existing refs are left alone — safe to run twice);
    2) activates a new configuration version with inventory.source = "listings" and the preset's vocabulary (offerings are kept in the
       stored configuration as a record, but no longer used by the assistant). The previous version stays in history for rollback."""
    from hooze.config_engine.activation import activate
    from hooze.config_engine.compiler import _slug
    from hooze.config_engine.presets import PRESETS
    from hooze.config_engine.schema import BusinessConfig
    c = get_container(request)
    db = c.pdb.for_tenant(tenant_id)
    row = first(await db.table("tenant_configs").select("*").eq("status", "active").limit(1).execute())
    if not row:
        raise HTTPException(409, "This client has no active configuration yet.")
    bc = BusinessConfig.model_validate(row["config"])
    if bc.sales_process.goal != "consult_and_book":
        raise HTTPException(409, "Listings are for consult-and-book clients (e.g. real estate), not ordering clients.")
    preset = PRESETS[body.preset]
    created = skipped = 0
    try:
        if body.import_offerings:
            have = {r["ref"] for r in ((await db.table("listings").select("ref").execute()).data or [])}
            from hooze.capabilities.knowledge import is_internal_key
            from hooze.config_engine.offerings_inventory import offering_to_listing
            inv = Inv.from_config(preset["inventory"].model_dump(exclude={"source", "match_offerings"}), bc.identity.currency)
            for o in bc.offerings:
                ref = ("CFG-" + _slug(o.name))[:80]                    # stable: running this twice never copies a property twice
                if ref in have:
                    skipped += 1; continue
                # the same reading of an offering as the assistant's search uses (config_engine/offerings_inventory.py): rent or sale,
                # type, area, bedrooms, features. The agency's other details go into the description, internal ones into the notes.
                l = offering_to_listing(o, inv, bc.identity.currency, oid="")
                internal = "\n".join(f"{k}: {v}" for k, v in o.details.items() if is_internal_key(k)) or None
                desc = "\n".join(x for x in [l["description"], "\n".join(l["facts"])] if x)
                await db.table("listings").insert({
                    "ref": ref, "title": l["title"], "description": desc, "category": l["category"], "item_type": l["item_type"], "status": "available",
                    "price_minor": l["price_minor"], "price_period": l["price_period"], "currency": bc.identity.currency, "location": l["location"],
                    "city": l["city"], "attributes": l["attributes"], "features": l["features"], "media": l["media"], "url": l["url"],
                    "internal_notes": internal}).execute()
                created += 1
        if bc.inventory.source != "listings":
            bc.inventory = preset["inventory"].model_copy(deep=True)
            res = await activate(c.pdb, c.llm, tenant_id, bc, configs=c.configs, activated_by="platform:enable-listings")
            if not res.ok:
                raise HTTPException(422, {"message": "The configuration could not be activated with listings.", "report": res.report.to_dict()})
    except HTTPException:
        raise
    except Exception as e:
        raise _http(e)
    forget_vocab(tenant_id)
    await audit(db, actor_type="platform", actor_id="platform", action="listings.enable", data={"imported": created, "skipped": skipped}, events=c.events)
    return {"imported": created, "skipped": skipped, "inventory_source": "listings"}
