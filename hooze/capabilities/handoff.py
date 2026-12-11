"""Human handoff. Mandatory for every tenant.

Extracted from: pd `escalation.py` (escalate = mark HUMAN_REQUIRED + pause AI + system
message + alert), pd `intent_engine.user_requested_human`, pd notifications HUMAN_REQUESTED,
pd `_handle_pause_command` / `_handle_resume_command` (staff `resume <number>`).

Fixes carried in:
  * audit M6: bare "call me" matched "you can call me John". Patterns now require a
    request shape ("call me back", "call me please", or "call me" on its own) and reject
    "you can / just call me <name>".
  * audit M7: the human's name is config (`contact_name`), not hard-coded "Sadiq".
  * every tenant gets this automatically (tenant_runtime.py), because the pipeline's
    failure paths (LLM down, stuck qualification) depend on it.
"""
from __future__ import annotations
import re
from datetime import datetime, timedelta
from typing import Optional
from pydantic import BaseModel

from hooze.capabilities.base import Capability, GateResult, StaffCommand, register
from hooze.kernel.db import first
from hooze.runtime import guards
from hooze.runtime.actions import Tool
from hooze.runtime.models import ToolResult

DEFAULT_HUMAN_PATTERNS = [
    r"\b(speak|talk|chat)\s+(to|with)\s+(a\s+|an\s+|the\s+)?(human|person|agent|representative|manager|someone|somebody|real person)\b",
    r"\b(need|want|get me|give me)\s+(a\s+|an\s+)?(human|real person|agent|representative)\b",
    r"(?<!you can )(?<!just )\bcall\s+me\s+(back|now|please|asap|today|later|tomorrow)\b",
    r"(?<!you can )(?<!just )\bcall\s+me\s*[.!?]*$",
    r"\bgive\s+me\s+a\s+call\b",
]



DEFAULT_HANDBACK_HOURS = 24.0


def _hours_text(h: float) -> str:
    h = float(h)
    if h >= 48 and h % 24 == 0:
        return f"{int(h // 24)} days"
    return f"{h:g} hour{'' if h == 1 else 's'}"


async def handback_hours(db) -> float:
    """How long the team can stay silent in a chat they took over before the assistant answers the customer again (audit HZ-013).
    The agency sets it in the portal (Settings, stored with the hand-off contact); 0 = never. Without a setting: 24 hours."""
    try:
        row = first(await db.table("agency_settings").select("escalation").limit(1).execute())
        v = ((row or {}).get("escalation") or {}).get("handback_hours")
        return max(0.0, float(v)) if v is not None and str(v).strip() != "" else DEFAULT_HANDBACK_HOURS
    except Exception:
        return DEFAULT_HANDBACK_HOURS


async def set_ai_paused(db, contact_id: str, paused: bool, *, conversation_id: Optional[str] = None, note: Optional[str] = None) -> None:
    """Pause/resume the assistant for a contact. Two rows hold this state (`contacts.ai_paused` and `conversations.status`); they cannot be
    one transaction here. The pipeline treats a customer as paused if EITHER says so, so a half-done change is never a customer who is
    "resumed" but unanswered by accident: it is simply still paused. What goes wrong is the HUMAN being misled, so:
      * the writes are ordered so the contact flag (what the dashboard shows as "AI paused") only turns off LAST on resume and on FIRST
        on pause, i.e. after a failure the dashboard never shows "resumed" for a chat that is still silenced;
      * the caller must treat an exception as "not done" and say so (both callers do); repeating the call is safe (idempotent)."""
    status = {"status": "handoff" if paused else "active"}
    def conv():
        q = db.table("conversations").update(status)
        return q.eq("id", conversation_id) if conversation_id else q.eq("contact_id", contact_id)
    if paused:
        await db.table("contacts").update({"ai_paused": True}).eq("id", contact_id).execute()
        await conv().execute()
    else:
        await conv().execute()
        await db.table("contacts").update({"ai_paused": False}).eq("id", contact_id).execute()
    if note:
        # A dated line in the chat: what a person reading it sees, and when the team took over (the automatic hand-back counts from it).
        ids = [conversation_id] if conversation_id else [r["id"] for r in ((await db.table("conversations").select("id").eq("contact_id", contact_id).execute()).data or [])]
        for cid in ids:
            try:
                await db.table("messages").insert({"conversation_id": cid, "direction": "outbound", "sender_type": "system", "content": note,
                                                   "content_type": "system", "meta": {"kind": "takeover" if paused else "handback"}}).execute()
            except Exception:
                pass                                   # the note is a courtesy; the pause itself is done


class _NoArgs(BaseModel):
    reason: str = ""


class _Note(BaseModel):
    note: str


# Why the model handed chats over in the demo review (Dec 2026), none of which needed a person: "Customer wants property images", "wants a
# 4-bedroom rental, which is not available in current listings", "wants to proceed with finding a 4-bedroom bungalow within ₦4 million in
# nearby areas". Each one paused the assistant, and the customer waited for a person who had nothing more to offer than the list.
ASSISTANT_CAN = re.compile(r"\b(photos?|pictures?|images?|videos?|details?|brochures?|price|not (currently )?available|unavailable|no (exact |suitable |matching )?"
                           r"(match|listing|property|properties|option)|don'?t have|do not have|nothing (that )?(matches|fits)|(find|finding|search|searching|look(ing)? for)\b|"
                           r"nearby|surrounding|other areas?|within .{0,20}budget|budget|bedroom|proceed with (the |their |a |his |her )?(request|search|finding))", re.I)
UPSET = re.compile(r"\b(upset|angry|frustrat\w*|complain\w*|annoy\w*|rude|scam\w*|fraud|refund|dispute|lawyer|legal action|threat\w*|insult\w*)\b", re.I)
ASKED_FOR_PEOPLE = re.compile(r"\b(human|person|agent|someone|somebody|representative|manager|your team|the team|staff|call me|phone call|call you|whatsapp call)\b", re.I)
HANDOVER_TALK = [r"\b(connect(ing)?|put(ting)?|hand(ing)?|pass(ing)?|forward(ing)?|transfer(ring)?|escalat\w*|refer(ring)?|bring(ing)? in)\b.{0,60}\b(team|agent|colleague|person|human|someone|manager|specialist)\b",
                 r"\b(team|agent|colleague|someone|specialist)\b.{0,50}\b(will|'ll|is going to)\b.{0,40}\b(reach out|contact|get back|call|message|follow up|be in touch|assist)\b"]
MAX_NOTES_PER_DAY = 3


@register
class HandoffCapability(Capability):
    name = "handoff"

    def _who(self) -> str:
        return self.config.get("contact_name") or "a member of our team"

    def _patterns(self) -> list[str]:
        return DEFAULT_HUMAN_PATTERNS + list(self.config.get("human_request_patterns", []))

    async def escalate(self, turn, reason: str, **meta) -> None:
        """Pause the AI for this contact, mark the conversation, tell the humans. Idempotent."""
        if turn.contact.get("ai_paused"):
            return
        await turn.store.set_contact(turn.contact["id"], ai_paused=True)
        turn.contact["ai_paused"] = True
        await turn.store.set_conversation(turn.conversation["id"], status="handoff", handoff_reason=reason)
        turn.conversation["status"] = "handoff"
        await turn.db.table("messages").insert({
            "conversation_id": turn.conversation["id"], "direction": "outbound", "sender_type": "system",
            "content": f"Escalated to a human: {reason}", "content_type": "system", "meta": meta}).execute()
        await turn.events.warn("ESCALATED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="conversation",
                               ref_id=turn.conversation["id"], reason=reason, **meta)
        name = turn.contact.get("display_name") or "Unknown"
        slots = (turn.contact.get("attributes") or {}).get("slots") or {}
        detail = ", ".join(f"{k}={v}" for k, v in slots.items()) or "none captured yet"
        await self.ctx.outbox.notify_staff(
            f"🔔 Human needed ({reason})\n{name} — +{turn.contact['phone']}\nStage: {turn.state or turn.conversation.get('state')}\n"
            f"Known: {detail}\nReply RESUME {turn.contact['phone']} to hand the chat back to the assistant.")
        leads = (turn.capabilities or {}).get("leads")
        if leads:
            await leads.on_escalation(turn, reason)           # portal: urgent lead + in-app notification (best-effort)

    async def maybe_hand_back(self, turn) -> bool:
        """A customer writes into a chat the team took over, and the team has said nothing for `handback_hours`: the person handled it and
        moved on, or never got to it. Either way a returning customer must not meet silence (audit HZ-013). The assistant takes the chat
        back, the chat records it, and the team is told (WhatsApp + portal) so they can take over again in one tap. Returns True if resumed."""
        hours = await handback_hours(turn.db)
        if hours <= 0:
            return False
        rows = (await turn.db.table("messages").select("sender_type, created_at, meta").eq("conversation_id", turn.conversation["id"])
                .eq("direction", "outbound").order("created_at", desc=True).limit(20).execute()).data or []
        # the team's last word: a person's reply, the hand-off/takeover note, or (chats paused before notes existed) the last reply before it.
        # The assistant's own "I've passed that on" acknowledgements while waiting never count.
        last = next((m for m in rows if (m.get("meta") or {}).get("kind") != "handoff_ack"), None)
        if not last:
            return False
        try:
            quiet = turn.now - datetime.fromisoformat(str(last["created_at"]))
        except ValueError:
            return False
        if quiet < timedelta(hours=hours):
            return False
        try:
            await set_ai_paused(turn.db, turn.contact["id"], False, conversation_id=turn.conversation["id"],
                                note=f"The assistant took the chat back: no reply from the team for {_hours_text(hours)}.")
        except Exception as e:
            await turn.events.error("HANDOFF_TOGGLE_FAILED", tenant_id=turn.tenant_id, conversation=turn.conversation["id"], paused=False, error=str(e)[:200])
            return False
        turn.contact["ai_paused"] = False
        turn.conversation["status"] = "active"
        await turn.events.info("HANDOFF_AUTO_RESUMED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="conversation",
                               ref_id=turn.conversation["id"], quiet_hours=round(quiet.total_seconds() / 3600, 1))
        name = turn.contact.get("display_name") or ("+" + turn.contact.get("phone", ""))
        await self.ctx.outbox.notify_staff(f"🔔 {name} (+{turn.contact['phone']}) wrote again after {_hours_text(hours)} with no reply from the team, "
                                           f"so the assistant has taken the chat back.\nReply PAUSE {turn.contact['phone']} to take over again.")
        leads = (turn.capabilities or {}).get("leads")
        if leads:
            await leads.on_hand_back(turn)
        return True

    async def gate(self, turn) -> Optional[GateResult]:
        if any(re.search(p, turn.text, re.I) for p in self._patterns()):
            await self.escalate(turn, "HUMAN_REQUESTED")
            return GateResult(reply=f"Of course — I'm bringing in {self._who()} now. They'll message you shortly.")
        return None

    async def note_for_team(self, turn, note: str) -> bool:
        """Tell the team something WITHOUT handing the chat over: the assistant keeps the conversation going. Recorded in the chat (the portal
        shows it), sent to the staff numbers, and on the lead. At most MAX_NOTES_PER_DAY per chat, never the same note twice."""
        text = " ".join((note or "").split())[:300]
        if not text:
            return False
        since = (turn.now - timedelta(hours=24)).isoformat()
        try:
            recent = [m for m in (await turn.db.table("messages").select("content, meta, created_at").eq("conversation_id", turn.conversation["id"])
                                  .eq("sender_type", "system").gte("created_at", since).execute()).data or [] if (m.get("meta") or {}).get("kind") == "team_note"]
        except Exception:
            recent = []
        if len(recent) >= MAX_NOTES_PER_DAY or any((m.get("content") or "").endswith(text) for m in recent):
            return False
        await turn.db.table("messages").insert({"conversation_id": turn.conversation["id"], "direction": "outbound", "sender_type": "system",
                                                "content": f"Note for the team: {text}", "content_type": "system", "meta": {"kind": "team_note"}}).execute()
        await turn.events.info("TEAM_NOTE", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="conversation", ref_id=turn.conversation["id"])
        name = turn.contact.get("display_name") or "Unknown"
        await self.ctx.outbox.notify_staff(f"📝 {name} — +{turn.contact['phone']}\n{text}\n(For your information: the assistant is still handling this chat. "
                                           f"Reply PAUSE {turn.contact['phone']} to take over.)")
        leads = (turn.capabilities or {}).get("leads")
        if leads and hasattr(leads, "on_team_note"):
            await leads.on_team_note(turn, text)
        return True

    def _customer_wants_people(self, turn, reason: str) -> bool:
        return bool(ASKED_FOR_PEOPLE.search(turn.text or "") or UPSET.search(turn.text or "") or UPSET.search(reason or ""))

    def check_reply(self, turn, reply: str, results: list) -> Optional[str]:
        """A hand-off that was turned into a team note: the reply must not tell the customer a person is taking over."""
        if not turn.scratch.get("handoff_downgraded"):
            return None
        cleaned = guards.strip_sentences(reply, HANDOVER_TALK)
        if cleaned == reply.strip():
            return None
        if guards.has_words(cleaned):
            return cleaned
        listings = (turn.capabilities or {}).get("listings")
        return (listings.takeover_text(turn) if listings and hasattr(listings, "takeover_text") else None) or \
            "I can help you with that right here. Tell me a little more about what matters most to you, and I'll show you the best options we have."

    def tools(self) -> list[Tool]:
        async def request_human(turn, args: _NoArgs) -> ToolResult:
            if not self._customer_wants_people(turn, args.reason) and ASSISTANT_CAN.search(args.reason or ""):
                # the assistant can do this itself (show photos, the closest options): the team is told, the chat is NOT paused
                await self.note_for_team(turn, args.reason)
                turn.scratch["handoff_downgraded"] = True
                await turn.events.info("HANDOFF_DOWNGRADED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, reason=(args.reason or "")[:160])
                return ToolResult(ok=False, internal_error="not handed over: the assistant can do this itself; the team was sent a note")
            await self.escalate(turn, args.reason or "HUMAN_REQUESTED_BY_MODEL")
            return ToolResult(message=f"Understood — I'm bringing in {self._who()} to help you directly. They'll message you shortly.")

        async def note_for_team(turn, args: _Note) -> ToolResult:
            return ToolResult(data={"noted": await self.note_for_team(turn, args.note)})

        return [Tool("request_human", "hand the conversation to a person (this PAUSES you): ONLY if the customer asks for a person, is upset, or needs "
                     "something no tool can do (a negotiation, a complaint). Never to show details, photos, prices or links (share them yourself), and "
                     "never because we don't have what they want: then walk them through the closest options we do have", _NoArgs, request_human, self.name),
                Tool("note_for_team", "tell the team something worth knowing WITHOUT handing over (you keep helping): a need we can't meet today, a special "
                     "request, a strong lead. Say nothing to the customer about it unless they asked", _Note, note_for_team, self.name)]

    def staff_commands(self) -> list[StaffCommand]:
        async def _set(match: re.Match, actor: str, paused: bool) -> str:
            phone = re.sub(r"\D", "", match.group(1))
            row = first(await self.ctx.db.table("contacts").select("*").eq("phone", phone).limit(1).execute())
            if not row:
                return f"No contact found for {phone}."
            try:
                await set_ai_paused(self.ctx.db, row["id"], paused, note="The team took over this chat." if paused else "The team handed the chat back to the assistant.")
            except Exception as e:
                await self.ctx.events.error("HANDOFF_TOGGLE_FAILED", tenant_id=self.ctx.tenant_id, contact=phone[:6] + "****", paused=paused, error=str(e)[:200])
                return f"⚠️ I couldn't {'pause' if paused else 'resume'} the assistant for {phone} — nothing was confirmed. Please send the same message again."
            await self.ctx.events.info("HANDOFF_PAUSED" if paused else "HANDOFF_RESUMED", tenant_id=self.ctx.tenant_id, actor=actor[:6] + "****", contact=phone[:6] + "****")
            return f"{'Paused' if paused else 'Resumed'} the assistant for {phone}."

        async def resume(m, a): return await _set(m, a, False)
        async def pause(m, a): return await _set(m, a, True)
        return [StaffCommand("resume <number>", [r"^resume\s+(\+?\d{7,15})\s*$"], resume),
                StaffCommand("pause <number>", [r"^pause\s+(\+?\d{7,15})\s*$"], pause)]
