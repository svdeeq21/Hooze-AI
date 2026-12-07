"""Small shared helpers for portal data written from BOTH the API and the WhatsApp assistant: audit entries, in-app
notifications and the lead record. Every function here is best-effort for the assistant: if migration 0011 has not been
applied yet, the customer conversation must carry on exactly as before, so failures are logged once and swallowed.
"""
from __future__ import annotations
from datetime import datetime
from typing import Any, Optional

from hooze.kernel.db import first

_WARNED: set[str] = set()


def table_missing(exc: BaseException) -> bool:
    m = str(exc).lower()
    return ("does not exist" in m or "42p01" in m or "pgrst205" in m or "could not find the table" in m or "schema cache" in m)


async def _warn_once(events, key: str, tenant_id: Optional[str], exc: BaseException) -> None:
    if key in _WARNED or events is None:
        return
    _WARNED.add(key)
    await events.warn("PORTAL_WRITE_FAILED", tenant_id=tenant_id, what=key, error=str(exc)[:200],
                      hint="apply migrations/0011_agency_portal.sql" if table_missing(exc) else "")


async def audit(db, *, actor_type: str, actor_id: Optional[str], action: str, entity_type: str = "", entity_id: str = "", data: Optional[dict] = None,
                events=None) -> None:
    try:
        await db.table("audit_log").insert({"actor_type": actor_type, "actor_id": actor_id, "action": action, "entity_type": entity_type,
                                            "entity_id": str(entity_id or ""), "data": _jsonable(data or {})}).execute()
    except Exception as e:                     # an audit failure must not undo the user's (already committed) action; it IS reported
        await _warn_once(events, "audit_log", getattr(db, "tenant_id", None), e)


async def notify(db, *, kind: str, title: str, body: str = "", link: Optional[str] = None, user_id: Optional[str] = None, events=None) -> None:
    try:
        await db.table("notifications").insert({"kind": kind, "title": title[:200], "body": body[:1000], "link": link, "user_id": user_id, "read_by": []}).execute()
    except Exception as e:
        await _warn_once(events, "notifications", getattr(db, "tenant_id", None), e)


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    return v


# ── leads ────────────────────────────────────────────────────────────
STAGES = ["new", "qualified", "matched", "engaged", "booking_requested", "booking_scheduled", "negotiation", "won", "lost"]
CLOSED = {"won", "lost"}


def stage_rank(s: str) -> int:
    return STAGES.index(s) if s in STAGES else 0


async def lead_for_contact(db, contact_id: str) -> Optional[dict]:
    """The customer's OPEN lead, else their latest one. A customer can have several over time: a deal won last year stays won, and the
    new enquiry is a new lead (migrations/0012 allows one OPEN lead per customer instead of one lead ever)."""
    rows = (await db.table("leads").select("*").eq("contact_id", contact_id).order("created_at", desc=True).limit(20).execute()).data or []
    return next((r for r in rows if r.get("stage") not in CLOSED), rows[0] if rows else None)


async def lead_event(db, lead_id: str, kind: str, *, actor_type: str = "system", actor_id: Optional[str] = None, data: Optional[dict] = None) -> None:
    await db.table("lead_events").insert({"lead_id": lead_id, "kind": kind, "actor_type": actor_type, "actor_id": actor_id, "data": _jsonable(data or {})}).execute()


async def advance_lead(db, lead: dict, stage: str, *, actor_type: str = "assistant", actor_id: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Move a lead FORWARD automatically. Never backwards, never out of won/lost, never over a stage a person set further along."""
    cur = lead.get("stage") or "new"
    if cur in CLOSED or stage_rank(stage) <= stage_rank(cur):
        return lead
    patch = {"stage": stage, "stage_source": "auto"}
    await db.table("leads").update(patch).eq("id", lead["id"]).execute()
    await lead_event(db, lead["id"], "stage", actor_type=actor_type, actor_id=actor_id, data={"from": cur, "to": stage})
    lead.update(patch)
    return lead
