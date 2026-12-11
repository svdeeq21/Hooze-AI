"""Knowledge / RAG over tenant-owned records (listings, services, FAQs, policies).

Extracted from: pd `rag.py` (embed + match RPC + threshold fallback), pd `inventory.py`,
pd `firebase_sync.py` (content-hash diff so unchanged records aren't re-embedded),
pd `property_delivery.py` / `whatsapp.send_property_media_bundle` (verified-record delivery).

Three design decisions, all from pd's own postmortems:
  1. VERIFIED-RECORD DELIVERY. The LLM never writes a price, link or spec. It chooses a
     record (`share_item ref=K2`); the backend renders the card from the record and sends
     its media. pd's hallucinated-listing bugs ("Never announce a property title, price..."
     in the prompt) become structurally impossible instead of prompt-policed.
  2. SHORT REFS, NOT UUIDs, in prompts (K1, K2). The model can't hallucinate or leak an id.
  3. BOUNDED-CONCURRENCY SYNC (audit H9: pd embedded sequentially inside the live process,
     freezing the bot during a sync). And no arbitrary `LIMIT 20` before scoring (H8):
     ranking happens in the `match_knowledge` RPC over the whole tenant corpus.
"""
from __future__ import annotations
from datetime import datetime
import asyncio, hashlib, json, re
from dataclasses import dataclass, field
from typing import Any, Optional
from pydantic import BaseModel

from hooze.capabilities.base import Capability, register
from hooze.kernel.db import fetch_all, first
from hooze.runtime import guards
from hooze.runtime.actions import Tool
from hooze.runtime.models import ToolResult

CLAIM_PATTERNS = [r"\b(sending|sent|attached|attaching)\b.*\b(details|listing|photos?|pictures?|video|brochure|link)\b",
                  r"\bhere (is|are)\b.*\b(details|listing|photos?|link)\b"]


EMBED_RECIPE = "document-embeddings-v2"      # v1 = documents were embedded as search queries


@dataclass
class KnowledgeDoc:
    external_id: str
    title: str
    content: str
    kind: str = "general"
    data: dict = field(default_factory=dict)
    media: list = field(default_factory=list)        # [{"type": "image"|"video", "url": "..."}]
    is_active: bool = True

    def content_hash(self, recipe: str = "") -> str:
        # EMBED_RECIPE is part of the hash on purpose: changing how documents are embedded makes every stored vector stale, and a hash that
        # ignored it would skip them as "unchanged" forever. Bump it and the next activation re-embeds everything once.
        return hashlib.sha256(json.dumps([EMBED_RECIPE, recipe, self.title, self.content, self.kind, self.data, self.media, self.is_active], sort_keys=True, default=str).encode()).hexdigest()


async def sync_documents(db, embedder, docs: list[KnowledgeDoc], *, source: str, concurrency: int = 10, recipe: str = "") -> dict:
    """Idempotent hash-diff sync. Only new/changed docs are embedded; docs missing from the feed are deactivated."""
    existing = {r["external_id"]: r for r in await fetch_all(lambda: db.table("knowledge_items").select("id, external_id, content_hash, is_active").eq("source", source).order("id"))}
    sem, stats = asyncio.Semaphore(concurrency), {"created": 0, "updated": 0, "unchanged": 0, "deactivated": 0, "failed": 0}

    async def one(d: KnowledgeDoc):
        h, row = d.content_hash(recipe), existing.get(d.external_id)
        if row and row.get("content_hash") == h:
            stats["unchanged"] += 1
            return
        async with sem:
            try:
                emb = await embedder(f"{d.title}\n{d.content}")
            except Exception:
                stats["failed"] += 1
                return
        payload = {"kind": d.kind, "title": d.title, "content": d.content, "data": d.data, "media": d.media, "is_active": d.is_active,
                   "content_hash": h, "embedding": emb, "source": source, "external_id": d.external_id}
        if row:
            await db.table("knowledge_items").update(payload).eq("id", row["id"]).execute(); stats["updated"] += 1
        else:
            await db.table("knowledge_items").insert(payload).execute(); stats["created"] += 1

    await asyncio.gather(*(one(d) for d in docs))
    seen = {d.external_id for d in docs}
    for ext, row in existing.items():
        if ext not in seen and row.get("is_active"):
            await db.table("knowledge_items").update({"is_active": False}).eq("id", row["id"]).execute(); stats["deactivated"] += 1
    return stats


class _Share(BaseModel):
    ref: str


INTERNAL_KEY = re.compile(r"(^_|internal|\bnotes?\b|commission|landlord|owner'?s? (phone|contact|number)|cost price|margin|private|staff only|"
                          r"agent'?s? (phone|number|contact)|caretaker|vendor (phone|contact)|do not share|confidential)", re.I)


def is_internal_key(key: str) -> bool:
    """Details a business keeps for itself (notes, commission, landlord contacts ...). They are never shown to customers (audit HZ-003)."""
    return bool(INTERNAL_KEY.search(str(key or "").replace("_", " ")))


_INTERNAL_SEGMENT = re.compile(r"(?:(?<=^)|(?<=[\s.;]))([A-Z_a-z][\w ']{0,40}?):\s(.*?)(?=(?:\s[A-Z_a-z][\w ']{0,40}?:\s)|$)", re.S)


def strip_internal(text: str) -> str:
    """Remove "Internal notes: ...", "Commission: 10%" segments from a record's text (records compiled before the allow-list existed)."""
    return _INTERNAL_SEGMENT.sub(lambda m: "" if is_internal_key(m.group(1)) else m.group(0), text or "").strip()


def render_card(item: dict, fields: list[dict]) -> str:
    own = item.get("data") or {}
    data = {**own, "title": item.get("title", "")}
    lines = []
    header_done = False
    for f in fields:
        if is_internal_key(f.get("field", "")):
            continue
        if f["field"] == "title" and header_done:
            # a detail NAMED "title" (a land title: "Governor's Consent") is not the record's name; it used to replace the card's heading
            v = own.get("title")
        else:
            v = data.get(f["field"])
        header_done = header_done or f["field"] == "title"
        if v not in (None, "", []):
            lines.append(f.get("fmt", "{v}").format(v=", ".join(map(str, v)) if isinstance(v, list) else v))
    if len(lines) <= 1 and (item.get("content") or "").strip():
        # Only the title rendered (an FAQ or a record with no card fields): sending just the title posted a bare QUESTION to the customer
        # ("How do I get started?") with no answer. Include the record's text, trimmed.
        lines.append(strip_internal(item["content"]).strip()[:700])
    return "\n".join(lines) or item.get("title", "")


ASKS_TO_SEE = re.compile(r"\b(photos?|pictures?|pics?|images?|videos?|brochures?|documents?|pdf|details?|see it|show me|send (it|them|me)|"
                        r"see (the )?(inside|interior|rooms?|kitchen|compound|more)|inside (it|the \w+)|what (it|the \w+) looks? like|look inside)\b", re.I)


def search_text(turn) -> str:
    """What to look the records up with.

    The customer's latest words ALONE broke real demos: "Yes please" (to "want to see the photos?") or "can I see images" match no record,
    so the assistant had nothing it was allowed to show and handed the chat to a person; "my budget is 500 million" (with Lekki said one
    message earlier) found the Abuja listing and missed the Lekki one. So the search also uses what the customer told us (slots), what the
    assistant just said (it names the listing being discussed) and the customer's previous couple of messages."""
    parts = [turn.text]
    slots = ((turn.contact.get("attributes") or {}).get("slots") or {})
    known = "; ".join(f"{k}: {v}" for k, v in slots.items() if v not in (None, "", []))
    if known:
        parts.append(known)
    hist = turn.history or []
    last_bot = next((m.get("content") for m in reversed(hist) if m.get("sender_type") == "bot" and m.get("content")), "")
    if last_bot:
        parts.append(last_bot[:400])
    parts += [m["content"] for m in hist if m.get("sender_type") == "contact" and m.get("content")][-2:]
    return "\n".join(p for p in parts if p)[:1500]


def record_body(it: dict) -> str:
    """The record's text for the prompt, PRICE FIRST. Offerings were compiled with the price last, and the prompt keeps 600 characters of each
    record: in every live property record the price fell past the cut, so the assistant said "it doesn't list a price" (demo review, Dec 2026)."""
    body = strip_internal(it.get("content") or "")
    price = (it.get("data") or {}).get("price")
    if price and it.get("kind") != "faq":
        body = re.sub(r"\s*Price:\s*" + re.escape(str(price)) + r"\s*$", "", body).strip()
        body = f"Price: {price}. {body}"
    return body


def record_kind(it: dict) -> str:
    """FAQs are answers, not things to show: the model is told so (one was sent to a customer as a property card)."""
    return " (FAQ: answer from it in your own words; never share it as a card)" if it.get("kind") == "faq" else ""


def media_note(it: dict) -> str:
    """Tell the model what the record really has, so it never offers photos that don't exist (or refuses ones that do)."""
    kinds = [m.get("type", "image") for m in (it.get("media") or [])]
    if not kinds:
        return "no photos/videos/documents on file"
    n = {k: kinds.count(k) for k in ("image", "video", "document")}
    words = [f"{n['image']} photo{'s' if n['image'] != 1 else ''}" if n["image"] else "", f"{n['video']} video{'s' if n['video'] != 1 else ''}" if n["video"] else "",
             f"{n['document']} document{'s' if n['document'] != 1 else ''}" if n["document"] else ""]
    return ", ".join(w for w in words if w) + " on file (share_item sends them)"


def _requirements(turn) -> tuple[Optional[int], set[str]]:
    """(budget in minor units, area words) from the customer's recorded details, using the business's own question types."""
    specs = ((turn.config.capabilities.get("qualification") or {}).get("slots") or [])
    slots = ((turn.contact.get("attributes") or {}).get("slots") or {})
    budget, area = None, set()
    for s in specs:
        v = slots.get(s.get("name"))
        if v in (None, "", []):
            continue
        if s.get("type") == "money" and budget is None:
            try:
                budget = int(float(v)) * 100
            except (TypeError, ValueError):
                pass
        elif any(k in (s.get("name") or "").lower() for k in ("location", "area", "city", "neighbourhood", "neighborhood", "state")):
            area |= {w for w in re.findall(r"[a-z]+", str(v).lower()) if len(w) > 2 and w not in ("the", "and", "around", "near")}
    return budget, area


def rank_by_requirements(items: list[dict], turn) -> list[dict]:
    """Within budget and in the stated area first; then the closest meaning. Over-budget records are kept only as fallbacks and are
    labelled, so the assistant says so instead of presenting a ₦450m house to a ₦200m buyer as a fit."""
    budget, area = _requirements(turn)
    if budget is None and not area:
        return items
    ranked = []
    for i, it in enumerate(items):
        data = it.get("data") or {}
        price = data.get("price_minor")
        over = budget is not None and isinstance(price, (int, float)) and price > budget * 1.10
        text = f"{it.get('title', '')} {it.get('content', '')} {data.get('location', '')}".lower()
        in_area = bool(area) and any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text) for w in area)   # "port" must not match "airport"
        notes = []
        if area:
            notes.append("in the area they asked for" if in_area else "NOT in the area they asked for")
        if budget is not None and isinstance(price, (int, float)):
            notes.append("ABOVE their budget" if over else "within their budget")
        ranked.append(((0 if in_area or not area else 1) + (2 if over else 0), i, {**it, "_fit": ", ".join(notes)}))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [it for _, _, it in ranked]


KEYWORD_FALLBACK_ROWS = 300
_STOP = set("""the and for you your with this that have has what how much can please pls want need looking like any are there from about get got
its yes yeah okay thanks thank hello good morning evening afternoon price show send see does will would could one some also just them they
how when where which who sir madam abeg dey wan make una fit how far""".split())


def customer_words(turn) -> set[str]:
    """Words the CUSTOMER used (latest + previous two messages + their recorded details): what a keyword search should look for."""
    slots = ((turn.contact.get("attributes") or {}).get("slots") or {})
    said = [turn.text or "", *[m["content"] for m in (turn.history or []) if m.get("sender_type") == "contact" and m.get("content")][-2:],
            *[str(v) for v in slots.values() if v not in (None, "", [])]]
    return {w for w in re.findall(r"[a-z0-9]+", " ".join(said).lower()) if len(w) > 2 and w not in _STOP}


def keyword_rank(rows: list[dict], words: set[str]) -> list[dict]:
    """Records ordered by how many of the customer's words they contain (title words count three times)."""
    scored = []
    for i, r in enumerate(rows):
        title = set(re.findall(r"[a-z0-9]+", (r.get("title") or "").lower()))
        body = set(re.findall(r"[a-z0-9]+", f"{r.get('content') or ''} {(r.get('data') or {}).get('location') or ''}".lower()))
        score = 3 * len(words & title) + len(words & body)
        if score:
            scored.append((-score, i, r))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [r for _, _, r in scored]


@register
class KnowledgeCapability(Capability):
    name = "knowledge"

    def _skip(self) -> set:
        """Record kinds another capability presents: the properties, when the listings search owns them (config_engine/offerings_inventory)."""
        return set(self.config.get("skip_kinds") or [])

    async def _keyword_fallback(self, turn) -> list[dict]:
        """When the smart (meaning-based) search is down - no embedding provider, a quota, an outage - look for the customer's own words
        in the business's records instead of answering "lookup unavailable" (audit HZ-020: real turns went out with no records at all).
        Reads at most KEYWORD_FALLBACK_ROWS of the newest records: a degraded mode, and labelled as such in the prompt."""
        words = customer_words(turn)
        if not words:
            return []
        try:
            rows = (await turn.db.table("knowledge_items").select("id, kind, title, content, data, media, is_active").eq("is_active", True)
                    .order("updated_at", desc=True).limit(KEYWORD_FALLBACK_ROWS).execute()).data or []
        except Exception:
            return []
        top_k = self.config.get("top_k", 5)
        rows = [r for r in rows if r.get("kind") not in self._skip()]
        return rank_by_requirements(keyword_rank(rows, words)[: top_k * 3], turn)[:top_k]

    async def _recent(self, turn, have: set) -> list[dict]:
        """Records the customer was shown or told about on recent turns stay available, so "yes", "send it" and "the pictures?" still work."""
        ids = [i for i in ((turn.contact.get("attributes") or {}).get("recent_items") or []) if i not in have]
        if not ids:
            return []
        rows = (await turn.db.table("knowledge_items").select("id, kind, title, content, data, media, is_active").in_("id", ids).execute()).data or []
        by_id = {r["id"]: r for r in rows if r.get("is_active", True) and r.get("kind") not in self._skip()}
        return [by_id[i] for i in ids if i in by_id]

    async def context(self, turn) -> str:
        degraded = False
        try:
            emb = await turn.llm.embed(turn.tenant_id, search_text(turn), fail_fast=True)
            top_k = self.config.get("top_k", 5)
            # Ask for more candidates than we show, then rank by what the customer TOLD us (budget, area) before meaning-similarity:
            # meaning-based search cannot do "under ₦200m" and, among 1,000 similar listings, easily ranks another area first.
            params = {"p_embedding": emb, "p_threshold": self.config.get("threshold", 0.30), "p_count": max(top_k * 6, 30), "p_kind": None}
            found = [it for it in (await turn.db.rpc("match_knowledge", params).execute()).data or [] if it.get("kind") not in self._skip()]
            items = rank_by_requirements(found, turn)[:top_k]
            items = items + await self._recent(turn, {it["id"] for it in items})
        except Exception as e:
            await turn.events.warn("KNOWLEDGE_LOOKUP_FAILED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, error=str(e)[:160])
            items = await self._keyword_fallback(turn)
            if not items:
                if self._skip():
                    return "FAQS AND POLICIES: (lookup unavailable — don't quote a policy or fee you can't see; properties are in the PROPERTY SEARCH block)"
                return "RELEVANT RECORDS: (lookup unavailable — do not state specifics; offer to have a person follow up)"
            items = items + await self._recent(turn, {it["id"] for it in items})
            degraded = True
            await turn.events.info("KNOWLEDGE_KEYWORD_FALLBACK", tenant_id=turn.tenant_id, trace_id=turn.trace_id, found=len(items))
        refs = {f"K{i + 1}": it for i, it in enumerate(items)}
        turn.scratch["knowledge_refs"] = refs
        turn.scratch["knowledge_recent"] = [it["id"] for it in items[:3]]
        if not refs:
            if self._skip():
                # the properties are in the search block; "say you'll check" here invited "let me check other areas for you" (demo review, Dec 2026)
                return "FAQS AND POLICIES: (none matched this message). Everything about properties is in the PROPERTY SEARCH block."
            return "RELEVANT RECORDS: (none matched). Do not invent any; say you'll check, or ask what they're looking for."
        lines = [("RELEVANT RECORDS (verified, but found by KEYWORD because the smart search is down: they may not be the best matches, so "
                  "check each fits what the customer asked before offering it). " if degraded else "RELEVANT RECORDS (verified). ")
                 + "State ONLY what is written here. Answer questions in your own words from the record text.",
                 "To SHOW a record (the customer asks for details, photos, pictures, a video, the brochure or the link, or says yes when you offered "
                 "to show it), propose share_item with its ref: it sends the full card and the files listed. Never hand the chat to a person "
                 "for this, and never offer photos a record doesn't have."]
        for ref, it in refs.items():
            fit = it.get("_fit")
            lines.append(f"[{ref}] {guards.record_text(it.get('title', ''), 200)}{record_kind(it)}: {guards.record_text(record_body(it), 600)} [{media_note(it)}]" + (f" [{fit}]" if fit else ""))
        return "\n".join(lines)

    async def after_turn(self, turn) -> None:
        """Remember which records were in play this turn (shared ones first), for the next turn's follow-up questions."""
        shared = [r.data.get("item_id") for r in (turn.results or []) if r.tool == "share_item" and r.ok and r.data.get("item_id")]
        recent = list(dict.fromkeys([*shared, *(turn.scratch.get("knowledge_recent") or [])]))[:4]
        attrs = dict(turn.contact.get("attributes") or {})
        if not recent or attrs.get("recent_items") == recent:
            return
        attrs["recent_items"] = recent
        turn.contact["attributes"] = attrs
        try:
            await turn.store.set_contact(turn.contact["id"], attributes=attrs)
        except Exception as e:
            await turn.events.warn("RECENT_ITEMS_RECORD_FAILED", tenant_id=turn.tenant_id, error=str(e)[:120])

    def tools(self) -> list[Tool]:
        async def share_item(turn, args: _Share) -> ToolResult:
            if guards.is_pure_greeting(turn.text):
                return ToolResult(ok=False, internal_error="not shared: the customer only said hello")      # never an unrequested card on "Hello"
            item = (turn.scratch.get("knowledge_refs") or {}).get(args.ref.strip().upper())
            if not item:
                return ToolResult(ok=False, internal_error=f"unknown ref {args.ref}")
            if item.get("kind") == "faq":
                # an FAQ is an answer, not an offering: "Which locations do you cover?" went to a customer as a property card
                return ToolResult(ok=False, internal_error=f"{args.ref} is an FAQ, not something to show")
            attrs = dict(turn.contact.get("attributes") or {})
            shared = dict(attrs.get("shared_items") or {})
            last, now = shared.get(item["id"]), self.ctx.clock()
            asked = bool(ASKS_TO_SEE.search(turn.text or ""))       # the customer explicitly asked to see it (again): always honour that
            if last and not asked and (now - datetime.fromisoformat(last)).total_seconds() < self.config.get("reshare_after_hours", 24) * 3600:
                # The same full card re-sent on every pitch is a brochure, not a conversation (real chat: the product card went to the same
                # prospect twice). Not ok => the model's "here are the details again" claim is stripped and its own short reply stands.
                return ToolResult(ok=False, internal_error=f"card for {item['id']} already shared recently")
            fields = self.config.get("card_fields") or [{"field": "title", "fmt": "*{v}*"}]
            await turn.out.text(render_card(item, fields), meta={"kind": "item_card", "item_id": item["id"]}, typing=False)
            if self.config.get("share_media", True):
                for m in (item.get("media") or [])[: self.config.get("max_media", 4)]:
                    await turn.out.media(m["url"], m.get("type", "image"))
            await turn.events.info("ITEM_SHARED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="knowledge_item", ref_id=item["id"])
            shared[item["id"]] = now.isoformat()
            attrs["shared_items"] = shared
            turn.contact["attributes"] = attrs
            try:
                await turn.store.set_contact(turn.contact["id"], attributes=attrs)
            except Exception as e:                       # the card WAS sent; a bookkeeping failure must not fail the tool
                await turn.events.warn("SHARED_ITEM_RECORD_FAILED", tenant_id=turn.tenant_id, error=str(e)[:120])
            return ToolResult(data={"item_id": item["id"], "title": item.get("title")})
        return [Tool("share_item", "send the full card (details, link, photos, videos, documents) of ONE record from RELEVANT RECORDS: whenever the customer asks to see it, "
                     "asks for its photos/pictures/video/brochure/link, or says yes to seeing it. Never to introduce the business or answer a general question", _Share, share_item, self.name)]

    def check_reply(self, turn, reply: str, results: list) -> Optional[str]:
        if any(r.tool in ("share_item", "share_listing") and r.ok for r in results):      # a card really went out (from either search)
            return None
        if any(re.search(p, reply, re.I) for p in CLAIM_PATTERNS):
            cleaned = guards.strip_sentences(reply, CLAIM_PATTERNS)
            return cleaned if guards.has_words(cleaned) else "Which one would you like the full details for?"
        return None
