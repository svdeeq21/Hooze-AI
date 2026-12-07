"""A reply-time target for chats the team took over.

When a customer asks for a person (or the team takes a chat over), the assistant goes quiet. If the team then doesn't answer, the
customer waits in silence. The hand-back rule (handoff.maybe_hand_back) only helps once the customer writes AGAIN, hours later. This
watches the clock instead: a customer whose last message in a taken-over chat has gone unanswered by a person for longer than the
agency's target (30 minutes unless they change it; 0 turns it off) gets the team told, once per wait:

  * a portal notification that opens the chat, and
  * a WhatsApp message to the agency's staff alert numbers (the same ones hand-offs already use).

The customer is never messaged by this. A reply from the team (from the portal or the operator console) ends the wait; the next message
from the customer starts a new one.

It runs in the maintenance loop for every agency at once, with ONE query for the waiting chats across all agencies (bounded), so it costs
the same with 3 agencies or 300. Checks are cheap and idempotent: a notification for this wait already exists => skip.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from typing import Optional

from hooze.kernel.db import first
from hooze.portal.service import notify, table_missing
from hooze.runtime.outbox import Outbox

DEFAULT_REPLY_TARGET_MINUTES = 30
MIN_TARGET = 5
LOOKBACK_HOURS = 24            # a wait older than a day is no longer "slow", it's a missed lead: the hand-back and the lead list handle it
MAX_WAITING = 500


def target_of(settings_row: Optional[dict]) -> int:
    v = ((settings_row or {}).get("escalation") or {}).get("reply_target_minutes")
    try:
        return max(0, int(v)) if v is not None else DEFAULT_REPLY_TARGET_MINUTES
    except (TypeError, ValueError):
        return DEFAULT_REPLY_TARGET_MINUTES


def _when(v) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


async def check_waiting(pdb, adapters, events, now: datetime, *, configs=None) -> dict:
    """One pass over every agency. Returns counts for the maintenance log."""
    out = {"waiting": 0, "alerted": 0}
    try:
        rows = (await pdb.table("conversations").select("id, tenant_id, contact_id, last_inbound_at").eq("status", "handoff")
                .gte("last_inbound_at", (now - timedelta(hours=LOOKBACK_HOURS)).isoformat())
                .lte("last_inbound_at", (now - timedelta(minutes=MIN_TARGET)).isoformat())
                .order("last_inbound_at").limit(MAX_WAITING).execute()).data or []
    except Exception as e:
        if table_missing(e):
            return out
        raise
    if not rows:
        return out
    tids = sorted({r["tenant_id"] for r in rows})
    try:
        settings = {s["tenant_id"]: s for s in (await pdb.table("agency_settings").select("tenant_id, escalation").in_("tenant_id", tids).execute()).data or []}
    except Exception as e:
        if not table_missing(e):
            raise
        settings = {}
    for r in rows:
        target = target_of(settings.get(r["tenant_id"]))
        since = _when(r.get("last_inbound_at"))
        if target <= 0 or since is None:
            continue
        waited = now - since
        if waited < timedelta(minutes=max(target, MIN_TARGET)):
            continue
        out["waiting"] += 1
        try:
            if await _alert(pdb, adapters, events, r, since, waited, configs):
                out["alerted"] += 1
        except Exception as e:                   # one agency's problem never stops the others
            await events.warn("REPLY_WATCH_FAILED", tenant_id=r["tenant_id"], conversation=r["id"], error=str(e)[:200])
    return out


async def _alert(pdb, adapters, events, conv: dict, since: datetime, waited: timedelta, configs) -> bool:
    tid, cid = conv["tenant_id"], conv["id"]
    db = pdb.for_tenant(tid)
    iso = since.isoformat()
    # a person answered after the customer's last message: not waiting
    if (await db.table("messages").select("id").eq("conversation_id", cid).eq("direction", "outbound").eq("sender_type", "human")
            .gte("created_at", iso).limit(1).execute()).data:
        return False
    link = f"/conversations?c={cid}"
    if (await db.table("notifications").select("id").eq("kind", "reply_overdue").eq("link", link).gte("created_at", iso).limit(1).execute()).data:
        return False                             # already told about this wait
    contact = first(await db.table("contacts").select("phone, display_name").eq("id", conv["contact_id"]).limit(1).execute()) or {}
    phone = contact.get("phone") or ""
    name = contact.get("display_name") or (f"+{phone}" if phone else "A customer")
    mins = int(waited.total_seconds() // 60)
    took = f"{mins} minutes" if mins < 120 else f"{mins // 60} hours"
    await notify(db, kind="reply_overdue", title=f"{name} has waited {took} for a reply",
                 body="The team took this chat over, so the assistant is quiet. Reply in Conversations, or hand the chat back to the assistant.",
                 link=link, events=events)
    await events.warn("REPLY_TARGET_MISSED", tenant_id=tid, ref_type="conversation", ref_id=cid, waited_minutes=mins)
    if configs is not None:
        cfg = await configs.load_active(tid)
        if cfg and cfg.staff_numbers:
            text = (f"⏰ {name}{f' (+{phone})' if phone and name != f'+{phone}' else ''} has waited {took} for a reply from the team. "
                    f"Reply to them, or send RESUME {phone} to hand the chat back to the assistant.")
            await Outbox(pdb, adapters, tid, cfg.staff_numbers, events).notify_staff(text)
    return True
