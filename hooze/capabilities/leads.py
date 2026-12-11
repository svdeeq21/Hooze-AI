"""Leads: every enquiry becomes a lead the agency can see, assign and follow up in the portal (migrations/0011).

The assistant moves a lead FORWARD only (new -> qualified -> matched -> engaged -> booking_requested); people move it anywhere,
and the assistant never overrides a stage a person set further along. The one exception is a customer who COMES BACK (audit HZ-013):
a lost lead is reopened, a won deal stays won and the new enquiry becomes a new lead; the team is told either way. Stages are generic sales stages,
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


RETURN_SIGNALS = {"share_item", "share_listing", "request_booking", "update_requirements"}
REOPEN_GRACE = timedelta(hours=2)


def lead_source(turn) -> str:
    return (turn.channel or {}).get("kind", "whatsapp").split("_")[0]


def is_test_chat(turn) -> bool:
    """The dashboard's test chat and prospects' demo links: the web channel, with made-up numbers starting 000 (no real WhatsApp number
    does). They are not the agency's customers, so they never become leads or notify the team (audit HZ-029)."""
    return (turn.channel or {}).get("kind") == "web_demo" or str(turn.contact.get("phone") or "").startswith("000")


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

    def _new_lead_row(self, turn, reqs: dict, summary: str, now, assignee: Optional[str]) -> dict:
        return {"contact_id": turn.contact["id"], "conversation_id": turn.conversation["id"], "stage": "new", "requirements": reqs, "summary": summary,
                "source": lead_source(turn), "last_activity_at": now.isoformat(), "assigned_user_id": assignee}

    async def _customer_is_back(self, turn, lead: dict, now) -> bool:
        """A lead that was won or lost, and the customer is genuinely enquiring again (audit HZ-013): they were shown an option, asked to
        book, changed what they want, or their chat left BOOKED/LOST. Never on "ok thanks". And never within REOPEN_GRACE of a person
        closing it: that is the same conversation still finishing, and the person's decision stands."""
        ok = {r.tool for r in (turn.results or []) if r.ok}
        if not (turn.scratch.get("reopened_from") or ok & RETURN_SIGNALS):
            return False
        try:
            closed = [e for e in ((await turn.db.table("lead_events").select("kind, data, created_at").eq("lead_id", lead["id"])
                                    .order("created_at", desc=True).limit(20).execute()).data or [])
                      if e.get("kind") == "stage" and (e.get("data") or {}).get("to") in CLOSED]
            if closed and now - datetime.fromisoformat(str(closed[0]["created_at"])) < REOPEN_GRACE:
                return False
        except Exception:
            pass
        return True

    async def _welcome_back(self, turn, lead: dict, name: str, reqs: dict, summary: str, now) -> dict:
        """A lost lead is reopened (same customer, same need, history kept). A won deal stays won and the new enquiry becomes a NEW lead, given
        to whoever won the last one. Without migration 0012 (one lead per customer, ever) the won lead is reopened instead."""
        db, was = turn.db, lead.get("stage")
        if was == "won":
            row = self._new_lead_row(turn, reqs, summary, now, lead.get("assigned_user_id") or await self._auto_assignee(db)) | {"priority": "high"}
            try:
                new = (await db.table("leads").insert(row).execute()).data[0]
            except Exception as e:
                if not is_unique_violation(e):
                    raise
                new = None
            if new:
                await lead_event(db, new["id"], "created", actor_type="assistant", data={"returning": True, "previous_lead_id": lead["id"]})
                await notify(db, kind="lead_returned", title=f"{name} is back with a new enquiry", body=summary or "A past customer is enquiring again.",
                             link=f"/leads/{new['id']}", user_id=new.get("assigned_user_id"), events=turn.events)
                return new
        patch = {"stage": "new", "stage_source": "auto", "lost_reason": None, "priority": "high", "last_activity_at": now.isoformat()}
        await db.table("leads").update(patch).eq("id", lead["id"]).execute()
        await lead_event(db, lead["id"], "reopened", actor_type="assistant", data={"from": was, **({"lost_reason": lead["lost_reason"]} if lead.get("lost_reason") else {})})
        await notify(db, kind="lead_returned", title=f"{name} is back", body=summary or f"They're enquiring again (this lead was marked {was}).",
                     link=f"/leads/{lead['id']}", user_id=lead.get("assigned_user_id"), events=turn.events)
        return {**lead, **patch}

    async def after_turn(self, turn) -> None:
        if is_test_chat(turn):
            return
        db, now = turn.db, self.ctx.clock()
        try:
            lead = await lead_for_contact(db, turn.contact["id"])
            reqs, summary = requirement_summary(turn)
            name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
            if lead and lead.get("stage") in CLOSED and await self._customer_is_back(turn, lead, now):
                lead = await self._welcome_back(turn, lead, name, reqs, summary, now)
            created = False
            if not lead:
                assignee = await self._auto_assignee(db)
                row = self._new_lead_row(turn, reqs, summary, now, assignee)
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

    async def on_hand_back(self, turn) -> None:
        if is_test_chat(turn):
            return
        name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
        lead = None
        try:
            lead = await lead_for_contact(turn.db, turn.contact["id"])
            if lead:
                await lead_event(turn.db, lead["id"], "handback", actor_type="system", data={"auto": True})
        except Exception as e:
            await _warn_once(turn.events, "leads_handback", turn.tenant_id, e)
        await notify(turn.db, kind="handoff_resumed", title=f"{name} wrote again — the assistant took the chat back",
                     body="Nobody from the team had replied for a while. Open the chat and take it over if you want to answer yourself.",
                     link=f"/conversations?c={turn.conversation['id']}", user_id=(lead or {}).get("assigned_user_id"), events=turn.events)

    async def on_customer_waiting(self, turn) -> None:
        """A customer writes into a chat the team took over: tell the team in the portal, at most once an hour per chat (no flood)."""
        if is_test_chat(turn):
            return
        try:
            link = f"/conversations?c={turn.conversation['id']}"
            since = (self.ctx.clock() - timedelta(hours=1)).isoformat()
            recent = (await turn.db.table("notifications").select("id").eq("kind", "customer_waiting").eq("link", link).gte("created_at", since).limit(1).execute()).data
            if recent:
                return
            lead = await lead_for_contact(turn.db, turn.contact["id"])
            name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
            await notify(turn.db, kind="customer_waiting", title=f"{name} is waiting for your reply", body=(turn.text or "")[:200],
                         link=link, user_id=(lead or {}).get("assigned_user_id"), events=turn.events)
        except Exception as e:
            await _warn_once(turn.events, "leads_waiting", turn.tenant_id, e)

    async def on_team_note(self, turn, text: str) -> None:
        """The assistant noted something for the team without handing over: it goes on the lead's timeline and to the portal's bell."""
        if is_test_chat(turn):
            return
        try:
            name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
            lead = await lead_for_contact(turn.db, turn.contact["id"])
            if lead:
                await lead_event(turn.db, lead["id"], "note", actor_type="assistant", data={"text": text})
            await notify(turn.db, kind="assistant_note", title=f"Note about {name}", body=text, link=f"/conversations?c={turn.conversation['id']}",
                         user_id=(lead or {}).get("assigned_user_id"), events=turn.events)
        except Exception as e:
            await _warn_once(turn.events, "leads_note", turn.tenant_id, e)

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
