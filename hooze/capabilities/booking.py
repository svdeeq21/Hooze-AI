"""Booking: viewing / appointment / inspection / consultation requests with human confirmation.

Extracted from: pd `booking.py` (create_inspection_request / confirm_inspection, dateparser
suggestion), pd `InspectionConfirmRequest` validation (audit M3), pd notifications
INSPECTION_REQUEST + BOOKING_CONFIRMED.

Integrity (audit H5): confirming/declining touches the booking AND the conversation, so it goes through
one Postgres function (`confirm_booking_tx`) — commit both or neither. Creating a booking is a single insert
(one write => nothing to get out of sync); the playbook state change is derived from the tool result.
The customer's own words are kept (`preferred_text`) next to a parsed `suggested_at` that a human confirms
— it never becomes a booking time on its own (audit M4).
"""
from __future__ import annotations
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional
from pydantic import BaseModel

from hooze.capabilities.base import Capability, register
from hooze.kernel.db import first
from hooze.portal.service import _warn_once, advance_lead
from hooze.runtime.actions import Tool
from hooze.runtime.models import BusinessRuleError, ToolResult


# what a model writes as the subject when it means "the one we're talking about": the record's own title says it better
GENERIC_SUBJECT = re.compile(r"^(?:an?|the|this|that|my)?\s*(?:viewing|inspection|visit|appointment|booking|tour|meeting|property|house|home|flat|"
                             r"apartment|shop|office|land|plot|place|unit|one|it)s?$", re.I)


class _Request(BaseModel):
    subject: str = ""
    preferred_time: str
    listing_ref: Optional[str] = None          # e.g. "L2" from the search block; defaults to the record being discussed


class BookingConflict(Exception):
    """The agent or the property already has a confirmed inspection overlapping that time."""


class BookingNotAllowed(Exception):
    """The requested time falls on a holiday / temporary closure, or outside inspection hours."""


async def agency_settings(db) -> dict:
    try:
        return first(await db.table("agency_settings").select("*").limit(1).execute()) or {}
    except Exception:
        return {}                                  # migration 0011 not applied: no closures / holidays to respect


def closed_reason(settings: dict, local_day: str) -> Optional[str]:
    """Why the agency is unavailable on a YYYY-MM-DD local date, or None."""
    for h in settings.get("holidays") or []:
        if (h or {}).get("date") == local_day:
            return f"closed for {h.get('label') or 'a holiday'}"
    c = settings.get("closure") or {}
    if c.get("from") and c.get("to") and c["from"][:10] <= local_day <= c["to"][:10]:
        return c.get("message") or "temporarily closed"
    return None


_TIME = re.compile(r"\d|\b(today|tomorrow|tonight|morning|afternoon|evening|noon|midday|weekend|week|month|asap|soon|whenever|any ?time|flexible|convenien\w*|"
                  r"up to you|(you're|youre|you are) free|mon(day)?|tue(s(day)?)?|wed(nesday)?|thu(r(s(day)?)?)?|fri(day)?|sat(urday)?|sun(day)?|"
                  r"jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(t(ember)?)?|oct(ober)?|nov(ember)?|dec(ember)?)\b", re.I)


def looks_like_a_time(text: str) -> bool:
    """A real answer to "when?": a number, a day, a date or part of the day, or an explicit "whenever / any time / flexible".
    NOT "yes", "ok", "any", "n/a" or "": what the model filled in when the customer only agreed, which produced a booking with no time and
    a confirmation reading "request for X ()". Deliberately NOT dateparser: it reads "ok" as a date in 2027, "any" as tomorrow, "n/a" as next week."""
    t = (text or "").strip()
    return len(t) >= 2 and bool(_TIME.search(t))


_NON_ANSWERS = {"", "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "any", "yes please", "yes i would", "i would", "n/a", "na", "none", "null",
                "unknown", "not specified", "tbd", "?"}


def gives_a_time(text: str) -> bool:
    """False for empty values and bare affirmations. The model, pushed to "propose immediately", filled preferred_time with "" or "yes" after a
    bare "yes I would": a request with no time went to the team and the confirmation printed empty parentheses. A flexible answer such as
    "whenever you're free" IS an answer (staff will propose a slot), so this is a deny-list, not a "must look like a clock time" test."""
    return re.sub(r"[^\w\s/?]", "", (text or "")).strip().lower() not in _NON_ANSWERS


def suggest_datetime(text: str, tz: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """"Saturday 11am" -> the next Saturday at 11:00 in the tenant's time zone. "Next" counts from `now`, the pipeline's clock (the same
    "today" the rest of the turn uses); without it dateparser read the machine's wall clock, so a turn and its suggestion could disagree."""
    try:
        import dateparser
        settings = {"PREFER_DATES_FROM": "future", "TIMEZONE": tz, "RETURN_AS_TIMEZONE_AWARE": True}
        if now is not None:
            settings["RELATIVE_BASE"] = now.astimezone(ZoneInfo(tz)).replace(tzinfo=None)
        return dateparser.parse(text, settings=settings)
    except Exception:
        return None


@register
class BookingCapability(Capability):
    name = "booking"

    def tools(self) -> list[Tool]:
        label = re.sub(r"\s*\brequests?\s*$", "", self.config.get("subject_label", "appointment") or "", flags=re.I).strip() or "appointment"   # HZ-027

        async def request_booking(turn, args: _Request) -> ToolResult:
            if not gives_a_time(args.preferred_time):
                raise BusinessRuleError(f"Happy to arrange that. What day and time would suit you for the {label}?")     # ask first; nothing is booked or sent to staff
            # Which record? An explicit ref, else the one being discussed. An unavailable record cannot be booked.
            refs = turn.scratch.get("listing_refs") or {}
            listing = refs.get((args.listing_ref or "").strip().upper()) if args.listing_ref else turn.scratch.get("listing_focus")
            if listing and listing.get("status", "available") != "available":
                raise BusinessRuleError(f"Sorry — *{listing['title']}* is no longer available ({listing.get('status')}). Would you like to see similar options?")
            subject = (args.subject or "").strip()
            if listing and (not subject or GENERIC_SUBJECT.match(subject) or subject.lower() in {label.lower(), f"{label.lower()} request"}):
                subject = listing.get("title") or subject        # "Done — I've sent your inspection request for *viewing*" (live-model run, Dec 2026)
            if not subject:
                raise BusinessRuleError(f"Sure — which one would you like the {label} for?")
            suggested = suggest_datetime(args.preferred_time, turn.config.timezone, turn.now)
            settings = await agency_settings(turn.db)
            if suggested and settings:
                why = closed_reason(settings, suggested.astimezone(ZoneInfo(turn.config.timezone)).date().isoformat())
                if why:
                    raise BusinessRuleError(f"We're {why} on {suggested:%A %d %B}. Would another day work for the {label}?")
            row_in = {"contact_id": turn.contact["id"], "conversation_id": turn.conversation["id"], "subject": subject[:200],
                      "preferred_text": args.preferred_time.strip()[:200], "suggested_at": suggested.isoformat() if suggested else None, "status": "pending"}
            # HZ-026: asking again for the same thing (often with a new time) updates the request the team already has; never a second one
            pending = (await turn.db.table("bookings").select("*").eq("contact_id", turn.contact["id"]).eq("status", "pending").execute()).data or []
            same = next((b for b in pending if (listing and b.get("listing_id") == listing["id"])
                         or (b.get("subject") or "").strip().lower() == row_in["subject"].strip().lower()), None)
            if same:
                args.subject = same.get("subject") or subject
                if (same.get("preferred_text") or "").strip().lower() == row_in["preferred_text"].lower():
                    return ToolResult(data={"booking_id": same["id"], "updated": True},
                                      message=f"Your {label} request for *{args.subject}* ({args.preferred_time}) is already with the team. "
                                              f"They'll confirm the exact slot with you shortly.")
                await turn.db.table("bookings").update({"preferred_text": row_in["preferred_text"], "suggested_at": row_in["suggested_at"]}) \
                    .eq("id", same["id"]).eq("status", "pending").execute()
                await turn.events.info("BOOKING_REQUEST_UPDATED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="booking", ref_id=same["id"])
                await self.ctx.outbox.notify_staff(
                    f"📅 {label.title()} request CHANGED\n{turn.contact.get('display_name') or 'Unknown'} — +{turn.contact['phone']}\n{label.title()}: {args.subject}\n"
                    f"Was: {same.get('preferred_text') or '—'}\nNow (their words): {args.preferred_time}\n"
                    + (f"Best guess: {suggested:%a %d %b, %I:%M%p} — please confirm with them; not booked yet.\n" if suggested else ""))
                return ToolResult(data={"booking_id": same["id"], "updated": True},
                                  message=f"Done — I've updated your {label} request for *{args.subject}* to {args.preferred_time}. "
                                          f"The team will confirm the exact slot with you shortly.")
            try:
                # a property from the configuration has no listings-table row to link (config_engine/offerings_inventory): its title is the subject
                linked = listing and not listing.get("virtual")
                row = (await turn.db.table("bookings").insert({**row_in, **({"listing_id": listing["id"]} if linked else {})}).execute()).data[0]
            except Exception:
                if not linked:
                    raise
                row = (await turn.db.table("bookings").insert(row_in).execute()).data[0]      # migration 0011 not applied: book without the link
            args.subject = subject
            await turn.events.info("BOOKING_REQUESTED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="booking", ref_id=row["id"])
            name = turn.contact.get("display_name") or "Unknown"
            await self.ctx.outbox.notify_staff(
                f"📅 New {label} request\n{name} — +{turn.contact['phone']}\n{label.title()}: {args.subject}\nPreferred time (their words): {args.preferred_time}\n"
                + (f"Best guess: {suggested:%a %d %b, %I:%M%p} — please confirm with them; not booked yet.\n" if suggested else ""))
            return ToolResult(data={"booking_id": row["id"]},
                              message=f"Done — I've sent your {label} request for *{args.subject}* ({args.preferred_time}) to the team. "
                                      f"They'll confirm the exact slot with you shortly.")
        return [Tool("request_booking", f"submit a {label} request ONLY once the customer has chosen what it is for AND given a specific day/time (if they only said yes, ask for "
                     f"the day and time first). listing_ref: the record's ref if it is one from the search block (else the one being discussed is used)", _Request, request_booking, self.name)]

    async def _finish(self, booking_id: str, status: str, when_iso: Optional[str], notes: Optional[str]) -> Optional[dict]:
        res = await self.ctx.db.rpc("confirm_booking_tx", {"p_booking_id": booking_id, "p_status": status, "p_confirmed_at": when_iso, "p_notes": notes}).execute()
        row = first(res)
        if not row:
            return None
        contact = first(await self.ctx.db.table("contacts").select("*").eq("id", row["contact_id"]).limit(1).execute())
        if contact:
            when = datetime.fromisoformat(when_iso).astimezone(ZoneInfo(self.ctx.config.timezone)) if when_iso else None     # show the customer THEIR local time
            msg = (f"✅ Confirmed: *{row['subject']}* on {when:%A %d %B at %I:%M%p}. See you then!" if status == "confirmed" and when
                   else f"Unfortunately we can't do that slot for *{row['subject']}*. Would another day work for you?")
            await self.ctx.outbox.send(contact["phone"], msg, conversation_id=row["conversation_id"])
        await self.ctx.events.info(f"BOOKING_{status.upper()}", tenant_id=self.ctx.tenant_id, ref_type="booking", ref_id=booking_id)
        if status == "confirmed":
            await self._lead_scheduled(row, actor_type="platform")          # confirmed from the operator console
        return row

    async def _lead_scheduled(self, row: dict, *, actor_type: str = "system", actor_id: Optional[str] = None) -> None:
        """A confirmed inspection moves its lead to booking_scheduled, WHOEVER confirmed it (agency portal or operator console): one rule,
        here, so the pipeline never disagrees with the calendar. Forward only (advance_lead never moves a lead back or out of won/lost).
        Best effort: the customer has already been told, so a lead problem (e.g. migration 0011 not applied yet) must not fail the call."""
        if not row.get("lead_id"):
            return
        try:
            lead = first(await self.ctx.db.table("leads").select("*").eq("id", row["lead_id"]).limit(1).execute())
            if lead:
                await advance_lead(self.ctx.db, lead, "booking_scheduled", actor_type=actor_type, actor_id=actor_id)
        except Exception as e:
            await _warn_once(self.ctx.events, "lead_scheduled", self.ctx.tenant_id, e)

    async def confirm(self, booking_id: str, when_iso: str, notes: Optional[str] = None) -> Optional[dict]:
        when = datetime.fromisoformat(when_iso)     # validate BEFORE it reaches a TIMESTAMPTZ column (audit M3); raises ValueError
        if when.tzinfo is None:
            # Staff type local wall-clock time ("2026-10-03T14:00"). Postgres would read an offset-less value as UTC, i.e. an hour
            # off for a Lagos tenant, while the customer's message said 2pm. Interpret it in the TENANT's timezone instead.
            when = when.replace(tzinfo=ZoneInfo(self.ctx.config.timezone))
        return await self._finish(booking_id, "confirmed", when.isoformat(), notes)

    async def decline(self, booking_id: str, notes: Optional[str] = None) -> Optional[dict]:
        return await self._finish(booking_id, "declined", None, notes)

    # ── agency portal: scheduling with conflict prevention (migrations/0011 schedule_booking_tx) ─────────────
    def _local(self, when_iso: str) -> datetime:
        when = datetime.fromisoformat(when_iso)
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo(self.ctx.config.timezone))
        return when

    async def _tell_customer(self, row: dict, text: str) -> None:
        contact = first(await self.ctx.db.table("contacts").select("phone").eq("id", row["contact_id"]).limit(1).execute())
        if contact:
            await self.ctx.outbox.send(contact["phone"], text, conversation_id=row["conversation_id"])

    async def schedule(self, booking_id: str, when_iso: str, duration: int, assigned_user_id: Optional[str], notes: Optional[str], *,
                       reschedule: bool = False, check_hours: bool = True, actor_type: str = "system", actor_id: Optional[str] = None) -> Optional[dict]:
        """Confirm (pending -> confirmed) or reschedule (confirmed -> confirmed at a new time). Refuses holidays / closures, times outside the
        inspection hours (unless check_hours=False), and any overlap with the same agent's or the same property's confirmed inspections."""
        from hooze.capabilities.availability import within_hours
        when = self._local(when_iso)
        local = when.astimezone(ZoneInfo(self.ctx.config.timezone))
        settings = await agency_settings(self.ctx.db)
        why = closed_reason(settings, local.date().isoformat())
        if why:
            raise BookingNotAllowed(f"The agency is {why} on {local:%A %d %B}.")
        hours = settings.get("inspection_hours") or {}
        if check_hours and hours:
            window = hours.get(str(local.weekday()), hours.get("default"))
            end = local + timedelta(minutes=duration)
            if not (within_hours(window, local) and within_hours(window, end - timedelta(minutes=1))):
                raise BookingNotAllowed(f"{local:%A %I:%M%p} is outside the inspection hours ({'closed that day' if not window else window[0] + '–' + window[1]}).")
        allowed = ["confirmed"] if reschedule else ["pending"]
        try:
            res = await self.ctx.db.rpc("schedule_booking_tx", {"p_booking_id": booking_id, "p_scheduled_at": when.isoformat(), "p_duration": duration,
                                                                 "p_assigned_user_id": assigned_user_id, "p_notes": notes, "p_allowed_from": allowed}).execute()
        except Exception as e:
            if "BOOKING_CONFLICT" in str(e):
                raise BookingConflict("That time overlaps another confirmed inspection for the same agent or the same property.") from e
            raise
        row = first(res)
        if not row:
            return None
        verb = "rescheduled to" if reschedule else "confirmed for"
        await self._tell_customer(row, f"✅ Your {self.config.get('subject_label', 'appointment')} for *{row['subject']}* is {verb} {local:%A %d %B at %I:%M%p}. See you then!")
        await self.ctx.events.info("BOOKING_RESCHEDULED" if reschedule else "BOOKING_CONFIRMED", tenant_id=self.ctx.tenant_id, ref_type="booking", ref_id=booking_id)
        await self._lead_scheduled(row, actor_type=actor_type, actor_id=actor_id)
        return row

    async def set_status(self, booking_id: str, status: str, *, reason: Optional[str] = None, tell_customer: bool = True) -> Optional[dict]:
        """declined / cancelled / completed / no_show, from the states where that makes sense."""
        allowed_from = {"declined": ["pending"], "cancelled": ["pending", "confirmed"], "completed": ["confirmed"], "no_show": ["confirmed"]}[status]
        cur = first(await self.ctx.db.table("bookings").select("*").eq("id", booking_id).limit(1).execute())
        if not cur or cur["status"] not in allowed_from:
            return None
        patch = {"status": status, **({"cancel_reason": reason} if status in ("declined", "cancelled") and reason else {}),
                 **({"completed_at": self.ctx.clock().isoformat()} if status == "completed" else {})}
        row = first(await self.ctx.db.table("bookings").update(patch).eq("id", booking_id).eq("status", cur["status"]).execute())
        if not row:
            return None                                       # changed by someone else in the meantime
        if tell_customer and status in ("declined", "cancelled"):
            await self._tell_customer(row, f"Unfortunately we can't go ahead with the {self.config.get('subject_label', 'appointment')} for *{row['subject']}*"
                                           + (f" ({reason})" if reason else "") + ". Would another day work for you?")
        await self.ctx.events.info(f"BOOKING_{status.upper()}", tenant_id=self.ctx.tenant_id, ref_type="booking", ref_id=booking_id)
        return row
