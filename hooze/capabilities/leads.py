"""Leads: every enquiry becomes a lead the agency can see, assign and follow up in the portal (migrations/0011).

The assistant moves a lead FORWARD only (new -> qualified -> matched -> engaged -> booking_requested); people move it anywhere,
and the assistant never overrides a stage a person set further along, nor reopens a won/lost lead. Stages are generic sales stages,
so a clinic or a school uses the same pipeline. The summary is written by code from the recorded requirements — no AI call.
Everything here runs AFTER the reply was sent and is best-effort: without the migration the conversation is unaffected.
"""
from __future__ import annotations
import re
from datetime import datetime, timedelta
from typing import Optional

from hooze.capabilities.base import Capability, register
from hooze.kernel.db import first, is_unique_violation
from hooze.portal.service import (CLOSED, _warn_once, advance_lead, lead_event, lead_for_contact, notify, stage_rank)


def requirement_summary(turn) -> tuple[dict, str]:
    attrs = turn.contact.get("attributes") or {}
    slots = {k: v for k, v in (attrs.get("slots") or {}).items() if v not in (None, "")}
    req = attrs.get("listing_req") or {}
    listings = (turn.capabilities or {}).get("listings")
    if listings and req:
        from hooze.capabilities.listings import describe_req
        text = describe_req(req, listings.inv)
    else:
        text = ""
    if not text:
        text = " · ".join(f"{k}: {v}" for k, v in slots.items())
    return {"slots": slots, **({"listing": req} if req else {})}, text[:400]


def lead_score(stage: str, req: dict, user_messages: int) -> int:
    s = {"new": 10, "qualified": 30, "matched": 45, "engaged": 60, "booking_requested": 75, "booking_scheduled": 85, "negotiation": 90, "won": 100, "lost": 0}.get(stage, 10)
    known = len([v for v in (req.get("slots") or {}).values() if v not in (None, "", "any")])
    return max(0, min(100, s + min(known, 3) * 3 + min(user_messages, 10)))


@register
class LeadsCapability(Capability):
    name = "leads"

    def _target_stage(self, turn) -> str:
        ok = {r.tool for r in (turn.results or []) if r.ok}
        if "request_booking" in ok:
            return "booking_requested"
        shared = "share_listing" in ok or "share_item" in ok
        focus = turn.scratch.get("listing_focus")
        mem = ((turn.contact.get("attributes") or {}).get("listing_mem") or {})
        if focus and mem.get("shown"):
            return "engaged"                      # asking about a specific option they were shown
        if shared:
            return "matched"
        qual = (turn.capabilities or {}).get("qualification")
        req = (turn.contact.get("attributes") or {}).get("listing_req") or {}
        criteria = sum(1 for k in ("category", "locations", "max_price_minor", "item_types", "attrs") if req.get(k))
        if (qual and qual.is_complete(turn.contact)) or criteria >= 2:
            return "qualified"
        return "new"

    async def _auto_assignee(self, db) -> Optional[str]:
        try:
            st = first(await db.table("agency_settings").select("auto_assign").limit(1).execute())
            if not (st and st.get("auto_assign")):
                return None
            agents = [u for u in ((await db.table("agency_users").select("id, role, is_active, is_available").execute()).data or [])
                      if u.get("is_active") and u.get("is_available") and u.get("role") in ("agent", "admin", "owner")]
            if not agents:
                return None
            open_leads = (await db.table("leads").select("assigned_user_id, stage").execute()).data or []
            load = {a["id"]: sum(1 for l in open_leads if l.get("assigned_user_id") == a["id"] and l.get("stage") not in CLOSED) for a in agents}
            return min(agents, key=lambda a: (a["role"] != "agent", load[a["id"]]))["id"]
        except Exception:
            return None

    async def after_turn(self, turn) -> None:
        db, now = turn.db, self.ctx.clock()
        try:
            lead = await lead_for_contact(db, turn.contact["id"])
            reqs, summary = requirement_summary(turn)
            name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
            created = False
            if not lead:
                assignee = await self._auto_assignee(db)
                row = {"contact_id": turn.contact["id"], "conversation_id": turn.conversation["id"], "stage": "new", "requirements": reqs, "summary": summary,
                       "source": (turn.channel or {}).get("kind", "whatsapp").split("_")[0], "last_activity_at": now.isoformat(), "assigned_user_id": assignee}
                try:
                    lead = (await db.table("leads").insert(row).execute()).data[0]
                    created = True
                except Exception as e:
                    if not is_unique_violation(e):
                        raise
                    lead = await lead_for_contact(db, turn.contact["id"])      # created by a concurrent turn
                if created:
                    await lead_event(db, lead["id"], "created", actor_type="assistant")
                    await notify(db, kind="lead_new", title=f"New enquiry: {name}", body=summary or "Requirements not captured yet",
                                 link=f"/leads/{lead['id']}", events=turn.events)
                    if assignee:
                        await lead_event(db, lead["id"], "assigned", actor_type="system", data={"to": assignee, "auto": True})
                        await notify(db, kind="lead_assigned", title=f"New lead assigned to you: {name}", link=f"/leads/{lead['id']}", user_id=assignee, events=turn.events)
            target = self._target_stage(turn)
            before = lead.get("stage") or "new"
            if stage_rank(target) > stage_rank(before) and before not in CLOSED:
                lead = await advance_lead(db, lead, target, now=now.isoformat())
            patch: dict = {}
            if reqs != (lead.get("requirements") or {}) or summary != (lead.get("summary") or ""):
                patch |= {"requirements": reqs, "summary": summary}
            last = lead.get("last_activity_at")
            if not last or now - datetime.fromisoformat(last) > timedelta(minutes=5) or patch:
                patch["last_activity_at"] = now.isoformat()
            score = lead_score(lead.get("stage") or target, reqs, turn.conversation.get("user_message_count", 0))
            if score != lead.get("score"):
                patch["score"] = score
            booked = next((r for r in (turn.results or []) if r.tool == "request_booking" and r.ok), None)
            if booked:
                if lead.get("priority") in (None, "low", "normal"):
                    patch["priority"] = "high"
                bid = (booked.data or {}).get("booking_id")
                updated = bool((booked.data or {}).get("updated"))          # the same request again / a new time (HZ-026), not a new one
                await lead_event(db, lead["id"], "booking", actor_type="assistant", data={"booking_id": bid, **({"updated": True} if updated else {})})
                try:
                    if bid:
                        await db.table("bookings").update({"lead_id": lead["id"]}).eq("id", bid).execute()
                except Exception:
                    pass
                bk = (turn.capabilities or {}).get("booking")                  # the tenant's own word for it (inspection, appointment...), not a fixed one
                label = re.sub(r"\s*\brequests?\s*$", "", ((bk.config.get("subject_label") if bk else "") or "appointment"), flags=re.I).strip() or "appointment"
                await notify(db, kind="inspection_requested", title=f"{label.capitalize()} {'request changed' if updated else 'requested'} by {name}", body=summary,
                             link="/inspections", user_id=lead.get("assigned_user_id"), events=turn.events)
            for sid in turn.scratch.get("listings_shared") or []:
                await lead_event(db, lead["id"], "listing_shown", actor_type="assistant", data={"listing_id": sid})
            if patch:
                await db.table("leads").update(patch).eq("id", lead["id"]).execute()
        except Exception as e:
            await _warn_once(turn.events, "leads", turn.tenant_id, e)

    async def on_escalation(self, turn, reason: str) -> None:
        """A customer needs a person: the lead becomes URGENT and everyone in the agency sees it (audit HZ-015)."""
        try:
            name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
            lead = await lead_for_contact(turn.db, turn.contact["id"])
            if lead:
                await turn.db.table("leads").update({"priority": "urgent", "last_activity_at": self.ctx.clock().isoformat()}).eq("id", lead["id"]).execute()
                await lead_event(turn.db, lead["id"], "handoff", actor_type="assistant", data={"reason": reason})
            await notify(turn.db, kind="handoff", title=f"{name} needs a person", body=reason.replace("_", " ").lower(),
                         link=f"/conversations?c={turn.conversation['id']}", events=turn.events)
        except Exception as e:
            await _warn_once(turn.events, "leads_escalation", turn.tenant_id, e)
