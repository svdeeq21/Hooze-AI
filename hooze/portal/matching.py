"""New stock meets old demand: when a listing arrives (added in the portal, imported, sent by the website) or comes back on the market,
the team is told which OPEN leads asked for exactly that.

Last month a customer wanted a 3-bed flat in Lekki under ₦5m and nothing fitted; today one is added. Without this, that lead stays cold
until someone happens to remember them. With it, the agent who owns the lead gets one portal notification ("2 new listings match 3 of
your leads") and opens the lead with the match in its history.

Rules:
  * EXACT matches only, judged by the same code the assistant uses (listings.evaluate) against the requirements saved on the customer.
    A near miss is not worth interrupting anyone for.
  * Never twice for the same lead and listing (a lead_events row records each one), and never for a listing the customer already saw or
    turned down.
  * The team decides what to say: the customer is NOT messaged automatically (outside WhatsApp's 24-hour window an unprompted message
    needs an approved template, and an unwanted one costs trust).
  * Bounded: at most MAX_LISTINGS new listings and the MAX_LEADS most recently active open leads per run, and the comparison runs in a
    worker thread so a 2,000-row import never stalls the customer chats.
  * Best-effort: any failure is logged and swallowed; the import or edit that triggered it has already succeeded.
"""
from __future__ import annotations
import asyncio
from typing import Optional

from hooze.capabilities.listings import Inv, empty_req, evaluate, has_criteria
from hooze.capabilities.recommend import short_money
from hooze.portal.service import CLOSED, STAGES, notify, table_missing

MAX_LISTINGS = 200
MAX_LEADS = 500
OPEN = [s for s in STAGES if s not in CLOSED]


async def _open_leads(db) -> list[dict]:
    return (await db.table("leads").select("id, contact_id, assigned_user_id, stage, updated_at").in_("stage", OPEN)
            .order("updated_at", desc=True).limit(MAX_LEADS).execute()).data or []


async def _in_chunks(db, table: str, cols: str, col: str, ids: list[str], extra=None) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(ids), 200):
        q = db.table(table).select(cols).in_(col, ids[i:i + 200])
        if extra:
            q = extra(q)
        out += (await q.execute()).data or []
    return out


def _pairs(listings: list[dict], wants: list[tuple[dict, dict, set]], inv: Inv) -> list[tuple[dict, dict]]:
    """(lead, listing) for every exact match. Pure and CPU-bound: run in a thread."""
    out = []
    for lead, req, skip in wants:
        for l in listings:
            if l["id"] in skip:
                continue
            if evaluate(l, req, inv).level == "exact":
                out.append((lead, l))
    return out


async def alert_matching_leads(db, inv: Inv, listing_ids: list[str], *, events=None, source: str = "portal") -> int:
    """Notify the team about open leads that the given listings (if available) match exactly. Returns how many lead/listing pairs were new."""
    try:
        ids = list(dict.fromkeys(i for i in listing_ids if i))[:MAX_LISTINGS]
        if not ids:
            return 0
        listings = [l for l in await _in_chunks(db, "listings", "*", "id", ids) if l.get("status") == "available"]
        if not listings:
            return 0
        leads = await _open_leads(db)
        if not leads:
            return 0
        contacts = {c["id"]: c for c in await _in_chunks(db, "contacts", "id, phone, display_name, attributes", "id", sorted({l["contact_id"] for l in leads}))}
        wants = []
        for lead in leads:
            a = (contacts.get(lead["contact_id"]) or {}).get("attributes") or {}
            req = {**empty_req(), **(a.get("listing_req") or {})}
            if not has_criteria(req):
                continue
            mem = a.get("listing_mem") or {}
            wants.append((lead, req, set(mem.get("shown") or []) | set(mem.get("rejected") or [])))
        if not wants:
            return 0
        pairs = await asyncio.to_thread(_pairs, listings, wants, inv)
        if not pairs:
            return 0
        lead_ids = sorted({lead["id"] for lead, _ in pairs})
        seen = {(e["lead_id"], (e.get("data") or {}).get("listing_id"))
                for e in await _in_chunks(db, "lead_events", "lead_id, data", "lead_id", lead_ids, extra=lambda q: q.eq("kind", "listing_match"))}
        fresh = [(lead, l) for lead, l in pairs if (lead["id"], l["id"]) not in seen]
        if not fresh:
            return 0
        for lead, l in fresh:
            await db.table("lead_events").insert({"lead_id": lead["id"], "kind": "listing_match", "actor_type": "system",
                                                  "data": {"listing_id": l["id"], "ref": l.get("ref"), "title": l.get("title"), "source": source}}).execute()
        await _tell(db, fresh, contacts, inv, events)
        if events is not None:
            await events.info("LISTING_MATCHED_LEADS", tenant_id=getattr(db, "tenant_id", None), pairs=len(fresh), leads=len({x[0]["id"] for x in fresh}), source=source)
        return len(fresh)
    except Exception as e:
        if events is not None:
            await events.warn("LISTING_MATCH_ALERT_FAILED", tenant_id=getattr(db, "tenant_id", None), error=str(e)[:200],
                              hint="apply migrations/0011_agency_portal.sql" if table_missing(e) else "")
        return 0


async def _tell(db, fresh: list[tuple[dict, dict]], contacts: dict, inv: Inv, events) -> None:
    """One notification per person: the lead's agent, or the whole team for leads nobody owns yet."""
    by_user: dict[Optional[str], list[tuple[dict, dict]]] = {}
    for lead, l in fresh:
        by_user.setdefault(lead.get("assigned_user_id"), []).append((lead, l))
    for uid, items in by_user.items():
        leads = list(dict.fromkeys(lead["id"] for lead, _ in items))
        listings = list(dict.fromkeys(l["id"] for _, l in items))
        lines = []
        for lead, l in items[:8]:
            c = contacts.get(lead["contact_id"]) or {}
            who = c.get("display_name") or (f"+{c['phone']}" if c.get("phone") else "A customer")
            price = short_money(l.get("price_minor"), l.get("currency") or inv.currency) if l.get("price_minor") else "price on request"
            lines.append(f"{who}: {l.get('title')} ({l.get('ref')}, {price})")
        if len(items) > 8:
            lines.append(f"…and {len(items) - 8} more")
        n_l, n_c = len(listings), len(leads)
        if n_l == 1 and n_c == 1:
            title = f"A new {inv.noun} matches what {lines[0].split(':')[0]} asked for"
        else:                                  # the noun is the agency's own word: never pluralised by guesswork
            whose = "of your open leads" if uid else "open leads"
            title = (f"{n_c} {whose} match" if n_c > 1 else f"1 {whose[:-1]} matches") + (f" a new {inv.noun}" if n_l == 1 else f" {n_l} new arrivals")
        await notify(db, kind="listing_match", title=title, body="\n".join(lines) + "\nOpen the lead to follow up; the customer has not been messaged.",
                     link=f"/leads/{leads[0]}" if n_c == 1 else "/leads", user_id=uid, events=events)
