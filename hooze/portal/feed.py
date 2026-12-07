"""The website feed: an agency's web developer sends Hooze the agency's listings straight from the website, so nobody re-types them.

How it is used (docs/LISTINGS_WEBHOOK.md is the developer guide; the portal generates one with the agency's own field values):
  1. The agency (or Hooze) creates a website key in the portal: Properties -> Website. The key is shown once; only its hash is stored.
  2. Their developer calls POST /v1/ingest/listings with the key whenever listings change (or on a schedule with all of them).
     Listings are matched by the agency's own reference (`ref`): a new ref creates a listing, a known ref updates it.
  3. Optionally POST /v1/ingest/listings/complete with every ref still on the website: listings that came from the website and are
     no longer there are archived (never deleted), so a sold property that simply vanished from the site is not offered again.

Rules that keep the agency's data safe:
  * The key can ONLY send listings for its own agency. It does not work anywhere else in the API.
  * Merge, never wipe: a field the website does not send keeps its value; to clear one, send it as null.
  * Out-of-order safe: a copy with an `updated_at` older than the one Hooze has is skipped.
  * A status the agency's team set in Hooze (e.g. "sold") is kept until the website itself changes that listing's status (_apply_status_rule).
  * Nothing is ever deleted. "Withdrawn" and missing-from-the-complete-list both mean status "archived".
  * Photos are downloaded through hooze/media/fetch.py (public https only) and stored in Hooze's own bucket, re-encoded and stripped of
    metadata. Customers are never sent the website's own links once a copy exists.
  * Text is data: HTML is stripped here, and every listing's text is cleaned again before the assistant reads it (guards.record_text).
"""
from __future__ import annotations
import asyncio, difflib, hashlib, html, json, re, secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from hooze.capabilities.listings import Inv, _norm, _num, type_groups_in
from hooze.capabilities.qualification import normalize_money
from hooze.kernel.db import first
from hooze.security import sha256_hex

FEED_VERSION = 1
KEY_PREFIX = "hzl_"
MAX_ITEMS = 200                 # listings per request
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_MEDIA = 20                  # photos/videos per listing from the website
MAX_COMPLETE_REFS = 20_000
MASS_ARCHIVE_MIN = 20           # a "complete" list may archive up to this many website listings without ?force=true, however few remain
MAX_KEYS = 5                    # active keys per agency (one per website/developer, plus room to rotate)
LOG_KEEP_DAYS = 30
RATE_PER_MINUTE = 60
MEDIA_TRIES = 3                 # a photo that keeps failing to download is dropped after this many deliveries
MIGRATION_HINT_0014 = "The website feed needs database migration 0014 (migrations/0014_website_listings_feed.sql). Ask Hooze support to apply it."

STATUSES = ("available", "unavailable", "reserved", "sold", "rented", "archived")
STATUS_WORDS = {
    "available": ["available", "active", "on market", "on the market", "listed", "published", "open", "vacant", "for sale", "for rent", "to let"],
    "unavailable": ["unavailable", "inactive", "off market", "off the market", "hidden", "paused", "draft", "not available"],
    "reserved": ["reserved", "under offer", "under contract", "pending", "on hold", "offer accepted"],
    "sold": ["sold", "sold out"],
    "rented": ["rented", "let", "leased", "taken", "occupied", "let agreed"],
    "archived": ["archived", "withdrawn", "deleted", "removed", "expired", "unpublished"],
}
PERIODS = ("total", "year", "month", "week", "night")
PERIOD_WORDS = {
    "total": ["total", "outright", "once", "one-off", "one off", "full", "sale", "lump sum"],
    "year": ["year", "yearly", "annual", "annually", "per annum", "pa", "p.a.", "p.a", "per year", "/year", "yr", "/yr", "a year"],
    "month": ["month", "monthly", "per month", "/month", "pm", "p.m.", "mo", "/mo", "a month"],
    "week": ["week", "weekly", "per week", "/week", "pw", "a week"],
    "night": ["night", "nightly", "per night", "/night", "daily", "per day", "a night"],
}
# Field names a developer may use for the same thing. The first one is the documented name.
ALIASES = {
    "ref": ["ref", "reference", "id", "listing_id", "property_id"],
    "updated_at": ["updated_at", "last_modified", "modified_at", "updated"],
    "title": ["title", "name", "headline"],
    "description": ["description", "details", "body", "summary"],
    "category": ["category", "transaction_type", "purpose", "offer_type"],
    "type": ["type", "property_type", "item_type"],
    "status": ["status", "availability"],
    "price": ["price", "amount", "asking_price"],
    "price_on_request": ["price_on_request"],
    "currency": ["currency"],
    "price_period": ["price_period", "period", "payment_period"],
    "location": ["location", "area", "neighbourhood", "neighborhood", "district"],
    "city": ["city", "town"],
    "attributes": ["attributes", "details_fields", "specs"],
    "features": ["features", "amenities", "facilities"],
    "images": ["images", "photos", "pictures", "gallery"],
    "videos": ["videos"],
    "media": ["media"],
    "url": ["url", "link", "page_url", "permalink"],
    "internal_notes": ["internal_notes", "notes", "private_notes"],
}
_FIELD_OF = {a: k for k, al in ALIASES.items() for a in al}


class FeedError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ── keys ───────────────────────────────────────────────────────────────────────
def new_key() -> tuple[str, str, str]:
    """(the key, its hash, a hint). Only the hash is stored; the key is shown once."""
    k = KEY_PREFIX + secrets.token_urlsafe(32)
    return k, sha256_hex(k), k[-4:]


def key_view(r: dict) -> dict:
    return {k: r.get(k) for k in ("id", "label", "hint", "created_by", "created_at", "last_used_at", "revoked_at")}


async def create_key(pdb, tenant_id: str, *, label: str, created_by: str) -> tuple[str, dict]:
    active = (await pdb.table("listing_feed_keys").select("id").eq("tenant_id", tenant_id).is_("revoked_at", "null").execute()).data or []
    if len(active) >= MAX_KEYS:
        raise FeedError(409, f"This agency already has {MAX_KEYS} active website keys. Revoke one you no longer use first.")
    plain, h, hint = new_key()
    row = (await pdb.table("listing_feed_keys").insert({"tenant_id": tenant_id, "key_hash": h, "hint": hint, "label": (label or "Website").strip()[:80] or "Website",
                                                         "created_by": created_by}).execute()).data[0]
    return plain, key_view(row)


async def list_keys(pdb, tenant_id: str) -> list[dict]:
    rows = (await pdb.table("listing_feed_keys").select("*").eq("tenant_id", tenant_id).order("created_at", desc=True).limit(50).execute()).data or []
    return [key_view(r) for r in rows]


async def revoke_key(pdb, tenant_id: str, key_id: str, now: datetime) -> dict:
    row = first(await pdb.table("listing_feed_keys").select("*").eq("tenant_id", tenant_id).eq("id", key_id).limit(1).execute())
    if not row:
        raise FeedError(404, "Key not found.")
    if not row.get("revoked_at"):
        row = first(await pdb.table("listing_feed_keys").update({"revoked_at": now.isoformat()}).eq("tenant_id", tenant_id).eq("id", key_id).execute()) or row
    return key_view(row)


# ── what the agency's configuration accepts ───────────────────────────────────
def spec(inv: Inv) -> dict:
    """The agency's own vocabulary: which categories, types, attributes and features its listings use."""
    return {"noun": inv.noun, "currency": inv.currency,
            "categories": {k: [w for w in ws if _norm(w) != _norm(k)][:8] for k, ws in inv.categories.items()},
            "types": {k: [w for w in ws if _norm(w) != _norm(k)][:8] for k, ws in inv.item_types.items()},
            "attributes": [{"name": a["name"], "label": a.get("label") or a["name"], "type": a.get("type", "text"), "values": a.get("values") or [],
                            "public": a.get("public", True)} for a in inv.attributes],
            "features": list(inv.features.keys()), "statuses": list(STATUSES), "periods": list(PERIODS)}


def json_schema(sp: Optional[dict] = None) -> dict:
    """JSON Schema (draft 2020-12) of one request body. With the agency's spec, the field descriptions list its own values."""
    sp = sp or {}
    cats = ", ".join(sp.get("categories") or {}) or "as agreed with the agency (e.g. rent, sale)"
    types = ", ".join(sp.get("types") or {}) or "as agreed with the agency (e.g. flat, duplex, land)"
    attr_props = {}
    for a in sp.get("attributes") or []:
        t = {"number": {"type": ["number", "string", "null"]}, "enum": {"type": ["string", "null"], "description": "one of: " + ", ".join(a["values"])}}.get(a["type"], {"type": ["string", "number", "boolean", "null"]})
        attr_props[a["name"]] = {**t, "title": a["label"] + ("" if a["public"] else " (team only, never shown to customers)")}
    listing = {
        "type": "object", "required": ["ref"],
        "properties": {
            "ref": {"type": ["string", "integer"], "maxLength": 80, "description": "Your own unique id for this listing. It never changes. Required."},
            "updated_at": {"type": ["string", "integer"], "description": "When the listing last changed on your website (ISO 8601, e.g. 2026-12-06T10:15:00Z, or unix seconds). Strongly recommended."},
            "title": {"type": "string", "maxLength": 300, "description": "Required for a new listing."},
            "description": {"type": "string", "description": "Plain text or HTML (tags are removed). Up to 5,000 characters are kept."},
            "category": {"type": "string", "description": f"Required for a new listing. One of: {cats}."},
            "type": {"type": "string", "description": f"One of: {types}. Two words are fine (\"semi-detached duplex\")."},
            "status": {"type": "string", "description": "available (default), unavailable, reserved, sold, rented or archived. Common words like \"let\" or \"under offer\" are understood."},
            "price": {"type": ["number", "string", "object", "null"], "description": "In the currency's main unit (naira, not kobo), e.g. 185000000 or \"185m\". null = price on request."},
            "currency": {"type": "string", "minLength": 3, "maxLength": 3, "description": f"Default {sp.get('currency') or 'NGN'}."},
            "price_period": {"type": "string", "description": "total (a sale), year, month, week or night."},
            "location": {"type": ["string", "object"], "description": "The area or neighbourhood, e.g. \"Lekki Phase 1\". Or an object {\"area\", \"city\"}."},
            "city": {"type": "string"},
            "attributes": {"type": "object", "properties": attr_props, "description": "These can also be sent at the top level, e.g. \"bedrooms\": 4."},
            "features": {"type": ["array", "string"], "items": {"type": "string"}, "description": "e.g. [\"swimming pool\", \"bq\"]"},
            "images": {"type": "array", "maxItems": MAX_MEDIA, "items": {"type": ["string", "object"]}, "description": "https:// links to the photos, first one first. Hooze keeps its own copy."},
            "videos": {"type": "array", "items": {"type": ["string", "object"]}, "description": "https:// links to MP4 videos under 16 MB."},
            "url": {"type": "string", "description": "The listing's page on your website."},
            "internal_notes": {"type": "string", "description": "For the agency's team only. Never shown to customers or the assistant."},
        },
        "additionalProperties": True,
    }
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "https://hooze.ai/schemas/listings-feed-v1.json",
            "title": "Hooze listings feed, version 1", "type": "object", "required": ["listings"],
            "properties": {"listings": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS, "items": listing}}}


# ── reading what the website sent ─────────────────────────────────────────────
_BREAKS = re.compile(r"(?i)<\s*(?:br|/p|/div|/li|/h[1-6]|/tr)\s*/?\s*>")
_SCRIPTS = re.compile(r"(?is)<(script|style)[^>]*>.*?</\1\s*>")
_TAGS = re.compile(r"<[^>]{0,1000}>")


def plain_text(value: Any, limit: int) -> str:
    s = str(value or "")
    s = _SCRIPTS.sub(" ", s)
    s = _BREAKS.sub("\n", s)
    s = _TAGS.sub(" ", s)
    s = html.unescape(s).replace("\r", "")
    lines = [" ".join(l.split()) for l in s.split("\n")]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return out[:limit]


def parse_time(v: Any) -> Optional[datetime]:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        secs = v / 1000 if v > 10**12 else v
        return datetime.fromtimestamp(secs, tz=timezone.utc)
    s = str(v).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s += "T00:00:00+00:00"
    s = s.replace("Z", "+00:00").replace("z", "+00:00")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?.*", s):
        s = s.replace(" ", "T", 1)
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _ts(v: Any) -> Optional[datetime]:
    try:
        return parse_time(v)
    except (ValueError, OverflowError, OSError):
        return None


def _word(table: dict, value: Any) -> Optional[str]:
    w = _norm(value)
    for k, words in table.items():
        if w == _norm(k) or w in {_norm(x) for x in words}:
            return k
    return None


def _media_list(raw: Any, kind: str, errors: list, warnings: list) -> list[dict]:
    out = []
    if raw in (None, ""):
        return out
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        errors.append(f"{kind}s: must be a list of https:// links")
        return out
    for i, m in enumerate(raw):
        url = (m.get("url") or m.get("src") or "") if isinstance(m, dict) else m
        t = (m.get("type") if isinstance(m, dict) and m.get("type") in ("image", "video") else kind)
        url = str(url or "").strip()
        if not url:
            continue
        if not url.lower().startswith("https://") or len(url) > 1000:
            warnings.append(f"{kind}s[{i}]: skipped, links must start with https:// ({url[:60]})")
            continue
        out.append({"type": t, "url": url})
    return out


def normalize(raw: Any, inv: Inv, *, existing: Optional[dict]) -> tuple[dict, list[str], list[str], Optional[datetime], list[dict] | None]:
    """One listing as the website sent it -> (the columns it sets, errors, warnings, its updated_at, its media or None if not sent).
    Only fields that are PRESENT are returned: a missing field keeps the stored value."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["each listing must be a JSON object"], [], None, None
    vals: dict[str, Any] = {}
    attr_names = {a["name"]: a for a in inv.attributes}
    top_attrs: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        f = _FIELD_OF.get(key)
        if f == "ref":
            continue                                           # read by _ref(), which also decides between "ref" and "id"
        if f:
            if f in vals:
                warnings.append(f"'{k}' ignored: '{f}' was already given")
                continue
            vals[f] = v
        elif key in attr_names:
            top_attrs[key] = v
        elif key in ("schema_version", "agent_ref", "restricted", "public_details", "address", "state", "country", "slug", "created_at"):
            if key == "address" and isinstance(v, str):
                vals.setdefault("_address", v)
            elif key == "public_details" and isinstance(v, dict):
                top_attrs |= {str(a).lower(): b for a, b in v.items() if str(a).lower() in attr_names}
            continue
        else:
            hint = difflib.get_close_matches(key, [*_FIELD_OF, *attr_names], n=1, cutoff=0.75)
            warnings.append(f"unknown field '{k}' ignored" + (f" (did you mean '{hint[0]}'?)" if hint else ""))
    out: dict[str, Any] = {}
    is_new = existing is None

    # updated_at
    when = None
    if "updated_at" in vals:
        try:
            when = parse_time(vals["updated_at"])
        except (ValueError, OverflowError, OSError):
            errors.append("updated_at: not a date and time (use ISO 8601, e.g. 2026-12-06T10:15:00Z)")
    # title / description
    if "title" in vals:
        t = plain_text(vals["title"], 400)
        if not t:
            errors.append("title: cannot be empty")
        elif len(t) > 300:
            warnings.append("title: cut to 300 characters"); t = t[:300]
        out["title"] = t[:300]
    elif is_new:
        errors.append("title: required for a new listing")
    if "description" in vals:
        d = plain_text(vals["description"], 20_000)
        if len(d) > 5000:
            warnings.append("description: cut to 5,000 characters"); d = d[:5000]
        out["description"] = d
    # category
    if inv.categories:
        if "category" in vals:
            c = _word(inv.categories, vals["category"])
            if c:
                out["category"] = c
            else:
                errors.append(f"category: '{str(vals['category'])[:40]}' is not one of {', '.join(inv.categories)}")
        elif is_new:
            errors.append(f"category: required for a new listing ({', '.join(inv.categories)})")
    elif "category" in vals and vals["category"] not in (None, ""):
        out["category"] = _norm(vals["category"])[:40] or None
    # type ("semi-detached duplex" keeps both words: the first is the type, the whole phrase is kept for matching)
    type_detail = None
    if "type" in vals:
        if vals["type"] in (None, ""):
            out["item_type"] = None
        else:
            groups = type_groups_in(str(vals["type"]), inv) if inv.item_types else []
            if groups:
                out["item_type"] = groups[0][0]
                type_detail = " ".join(groups[0]) if len(groups[0]) > 1 else ""
            else:
                out["item_type"] = _norm(vals["type"])[:60]
                if inv.item_types:
                    warnings.append(f"type: '{str(vals['type'])[:40]}' is not one of {', '.join(inv.item_types)}; it is kept, but a customer asking for a type won't match it exactly")
    # status
    if "status" in vals:
        s = _word(STATUS_WORDS, vals["status"])
        if s:
            out["status"] = s
        else:
            errors.append(f"status: '{str(vals['status'])[:40]}' is not one of {', '.join(STATUSES)}")
    elif is_new:
        out["status"] = "available"
    # price
    price_obj = vals.get("price") if isinstance(vals.get("price"), dict) else None
    if price_obj is not None:
        vals.setdefault("currency", price_obj.get("currency"))
        vals.setdefault("price_period", price_obj.get("period"))
        if price_obj.get("on_request"):
            vals["price_on_request"] = True
        vals["price"] = price_obj.get("amount")
    if vals.get("price_on_request") is True:
        out["price_minor"] = None
    elif "price" in vals:
        p = vals["price"]
        if p in (None, ""):
            out["price_minor"] = None
        else:
            amount = None if isinstance(p, (bool, list)) else float(p) if isinstance(p, (int, float)) else normalize_money(p)
            if amount is None and isinstance(p, str) and re.fullmatch(r"\s*\d+(\.\d+)?\s*", p):
                amount = float(p)
            if amount is None or amount < 0 or amount > 10**13:
                errors.append(f"price: '{str(p)[:40]}' is not an amount (send a number in the main unit, e.g. 185000000)")
            else:
                out["price_minor"] = int(round(amount * 100))
    if "currency" in vals and vals["currency"] not in (None, ""):
        cur = str(vals["currency"]).strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", cur):
            errors.append("currency: use a 3-letter code such as NGN")
        else:
            out["currency"] = cur
    if "price_period" in vals:
        if vals["price_period"] in (None, ""):
            out["price_period"] = None
        else:
            per = _word(PERIOD_WORDS, vals["price_period"])
            if per:
                out["price_period"] = per
            else:
                errors.append(f"price_period: '{str(vals['price_period'])[:30]}' is not one of {', '.join(PERIODS)}")
    # location
    loc = vals.get("location")
    if isinstance(loc, dict):
        vals.setdefault("city", loc.get("city") or loc.get("state"))
        loc = loc.get("area") or loc.get("sub_area") or loc.get("neighbourhood") or loc.get("name")
        vals["location"] = loc
    if "location" in vals:
        out["location"] = plain_text(loc, 120) or None
    if "city" in vals:
        out["city"] = plain_text(vals.get("city"), 120) or None
    # attributes (inside "attributes" or at the top level)
    attrs_in: dict[str, Any] = {}
    if "attributes" in vals:
        if isinstance(vals["attributes"], dict):
            for k, v in vals["attributes"].items():
                name = str(k).strip().lower()
                if name in attr_names:
                    attrs_in[name] = v
                else:
                    hint = difflib.get_close_matches(name, list(attr_names), n=1, cutoff=0.75)
                    warnings.append(f"attributes.{k}: not a detail this agency uses, ignored" + (f" (did you mean '{hint[0]}'?)" if hint else ""))
        elif vals["attributes"] is not None:
            errors.append("attributes: must be an object, e.g. {\"bedrooms\": 4}")
    attrs_in |= top_attrs
    if attrs_in or type_detail is not None or vals.get("_address"):
        merged = dict((existing or {}).get("attributes") or {})
        for name, v in attrs_in.items():
            a = attr_names[name]
            if v in (None, ""):
                merged.pop(name, None); continue
            if a.get("type") == "number":
                n = _num(v)
                if n is None:
                    errors.append(f"{name}: '{str(v)[:30]}' is not a number"); continue
                merged[name] = int(n) if float(n).is_integer() else n
            elif a.get("type") == "enum":
                c = next((x for x in a.get("values") or [] if _norm(x) == _norm(v)), None) or _word(a.get("aliases") or {}, v)
                if c:
                    merged[name] = c
                else:
                    warnings.append(f"{name}: '{str(v)[:30]}' is not one of {', '.join(a.get('values') or [])}, ignored")
            else:
                merged[name] = v if isinstance(v, bool) else plain_text(v, 300)
        if type_detail is not None:
            if type_detail:
                merged["type_detail"] = type_detail
            else:
                merged.pop("type_detail", None)
        out["attributes"] = merged
    # features
    if "features" in vals:
        fs = vals["features"]
        if isinstance(fs, str):
            fs = [x for x in re.split(r"[,;\n]", fs)]
        if fs is None:
            out["features"] = []
        elif not isinstance(fs, list):
            errors.append("features: must be a list of words, e.g. [\"pool\", \"bq\"]")
        else:
            feats = []
            for f in fs:
                t = plain_text(f, 60).lower()
                if t:
                    feats.append(_word(inv.features, t) or t)
            if len(feats) > 40:
                warnings.append("features: only the first 40 are kept")
            out["features"] = list(dict.fromkeys(feats))[:40]
    # media
    media = None
    if any(k in vals for k in ("images", "videos", "media")):
        media = [*_media_list(vals.get("media"), "image", errors, warnings), *_media_list(vals.get("images"), "image", errors, warnings),
                 *_media_list(vals.get("videos"), "video", errors, warnings)]
        seen, uniq = set(), []
        for m in media:
            if m["url"] not in seen:
                seen.add(m["url"]); uniq.append(m)
        if len(uniq) > MAX_MEDIA:
            warnings.append(f"only the first {MAX_MEDIA} photos/videos are kept")
        media = uniq[:MAX_MEDIA]
    # link, notes
    if "url" in vals:
        u = str(vals["url"] or "").strip()
        if u and not u.lower().startswith(("https://", "http://")):
            warnings.append("url: ignored, it must start with https://")
        else:
            out["url"] = u[:500] or None
    if "internal_notes" in vals:
        out["internal_notes"] = plain_text(vals["internal_notes"], 5000) or None
    return out, errors, warnings, when, media


def merge_media(current: list, sent: list[dict]) -> list[dict]:
    """The website's photos, in the website's order, reusing Hooze's copy of any photo already copied; photos the team added by hand in
    the portal (no source_url) are kept after them."""
    by_src = {m.get("source_url"): m for m in current or [] if isinstance(m, dict) and m.get("source_url")}
    out = []
    for m in sent:
        old = by_src.get(m["url"])
        out.append(dict(old) if old else {"type": m["type"], "url": m["url"], "source_url": m["url"], "pending": True})
    manual = [m for m in current or [] if isinstance(m, dict) and not m.get("source_url")]
    return (out + manual)[:30]


def _same_media(a: list, b: list) -> bool:
    key = lambda xs: [(m.get("source_url") or m.get("url"), m.get("type")) for m in xs or [] if isinstance(m, dict)]
    return key(a) == key(b)


# ── applying a delivery ───────────────────────────────────────────────────────
async def _existing(db, refs: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(refs), 100):
        rows = (await db.table("listings").select("*").in_("ref", refs[i:i + 100]).execute()).data or []
        out |= {r["ref"]: r for r in rows}
    return out


def _ref(raw: Any) -> Optional[str]:
    if not isinstance(raw, dict):
        return None
    for a in ALIASES["ref"]:
        if a in raw and raw[a] not in (None, "") and not isinstance(raw[a], (dict, list, bool)):
            return str(raw[a]).strip()[:81]
    return None


_BOOKKEEPING = {"source_status"}         # stored for the rules below, never reported to the developer as "changed"


def _apply_status_rule(row: dict, cur: Optional[dict], res: dict) -> None:
    """Who decides a listing's status when the website and the agency's team disagree.

    `source_status` is the status the website sent last time. The website's status applies when the website CHANGED it (it differs from
    what the website said before), or when nobody in Hooze changed it. A status the team set in Hooze (e.g. "sold") is kept while the
    website keeps sending the status it sent before: a nightly re-send of a stale "available" must not put a sold property back on offer.
    For a listing that never came from the website, the team's status is kept only against "available" (the risky direction)."""
    ws = row.get("status")
    if ws is None and cur and cur.get("status") == "archived" and cur.get("source_status") == "archived":
        row["status"] = ws = "available"                      # the website archived it (left out of a complete list, or DELETE) and sends it again
        res.setdefault("warnings", []).append("status: it was archived because your website left it out; sent again, it is available again")
    if ws is None:
        return
    row["source_status"] = ws
    if not cur or ws == cur.get("status"):
        return
    last, team = cur.get("source_status"), cur.get("status")
    if last is None:
        keep = ws == "available" and team != "available"
    else:
        keep = ws == last and team != last
    if keep:
        row.pop("status")
        res.setdefault("warnings", []).append(
            f"status: kept '{team}', set by the agency's team in Hooze. Your website still says '{ws}'"
            + (", as it did before. Change the status on your website (or the team changes it in Hooze) and Hooze follows."
               if last is not None else ". The team can make it available again in Hooze."))


async def upsert(db, inv: Inv, items: list, *, now: datetime, dry_run: bool) -> tuple[dict, list[str]]:
    """Apply one delivery. Returns (the response, ids of listings with photos to copy)."""
    refs = []
    for raw in items:
        r = _ref(raw)
        if r and len(r) <= 80:
            refs.append(r)
    existing = await _existing(db, list(dict.fromkeys(refs)))
    results, to_copy = [], []
    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    seen: set[str] = set()
    for i, raw in enumerate(items):
        ref = _ref(raw)
        res: dict[str, Any] = {"index": i, "ref": ref}
        if not ref:
            res |= {"result": "failed", "errors": ["ref: required (your own unique id for the listing)"]}
        elif len(ref) > 80:
            res |= {"result": "failed", "errors": ["ref: at most 80 characters"]}
        elif ref in seen:
            res |= {"result": "failed", "errors": ["ref: sent twice in this request; send each listing once"]}
        if res.get("result"):
            counts["failed"] += 1; results.append(res); continue
        seen.add(ref)
        cur = existing.get(ref)
        row, errors, warnings, when, media = normalize(raw, inv, existing=cur)
        if warnings:
            res["warnings"] = warnings
        if errors:
            counts["failed"] += 1; results.append({**res, "result": "failed", "errors": errors}); continue
        src_time = min(when, now) if when else now
        if when and when > now + timedelta(minutes=10):
            res.setdefault("warnings", []).append("updated_at is in the future; the time of receipt was used")
        stored = _ts((cur or {}).get("source_updated_at"))
        if cur and when and stored and when < stored:
            counts["skipped"] += 1
            results.append({**res, "result": "skipped", "id": cur["id"], "reason": f"older than the copy Hooze has (updated_at {stored.isoformat()})"})
            continue
        _apply_status_rule(row, cur, res)
        if media is not None:
            row["media"] = merge_media((cur or {}).get("media") or [], media)
        changes = {k: v for k, v in row.items() if not cur or (not _same_media(cur.get(k), v) if k == "media" else cur.get(k) != v)}
        shown = sorted(k for k in changes if k not in _BOOKKEEPING)
        pending = any(isinstance(m, dict) and m.get("pending") for m in (row.get("media") if "media" in row else (cur or {}).get("media")) or [])
        if cur and not shown and cur.get("source") == "website":
            counts["unchanged"] += 1
            results.append({**res, "result": "unchanged", "id": cur["id"]})
            if pending:
                to_copy.append(cur["id"])
            keep = dict(changes)                                   # bookkeeping only (what the website last said about the status)
            if when and (stored is None or when > stored):
                keep["source_updated_at"] = src_time.isoformat()
            if keep and not dry_run:
                await db.table("listings").update(keep).eq("id", cur["id"]).execute()
            continue
        meta = {"source": "website", "source_updated_at": src_time.isoformat()}
        if "status" in changes:
            meta["status_changed_at"] = now.isoformat()
        if dry_run:
            counts["created" if not cur else "updated"] += 1
            results.append({**res, "result": "created" if not cur else "updated", "changed": shown, "dry_run": True})
            continue
        if cur:
            out = first(await db.table("listings").update({**changes, **meta}).eq("id", cur["id"]).execute()) or cur
            counts["updated"] += 1
            results.append({**res, "result": "updated", "id": out["id"], "changed": shown})
        else:
            new = {"ref": ref, "description": "", "media": [], "features": [], "attributes": {}, "currency": inv.currency, **row, **meta}
            out = (await db.table("listings").insert(new).execute()).data[0]
            existing[ref] = out
            counts["created"] += 1
            results.append({**res, "result": "created", "id": out["id"]})
        if pending:
            to_copy.append(out["id"])
    resp = {"ok": counts["failed"] < len(items), "dry_run": dry_run, "received": len(items), **counts, "results": results}
    return resp, list(dict.fromkeys(to_copy))


async def withdraw(db, ref: str, *, now: datetime) -> dict:
    cur = first(await db.table("listings").select("*").eq("ref", ref).limit(1).execute())
    if not cur:
        raise FeedError(404, f"No listing with ref '{ref[:80]}'.")
    if cur.get("status") == "archived":
        return {"ok": True, "ref": ref, "result": "unchanged", "status": "archived"}
    await db.table("listings").update({"status": "archived", "status_changed_at": now.isoformat(), "source_updated_at": now.isoformat(),
                                       "source": "website", "source_status": "archived"}).eq("id", cur["id"]).execute()
    return {"ok": True, "ref": ref, "result": "archived", "status": "archived", "previous_status": cur.get("status")}


async def complete(db, refs: list[str], *, now: datetime, dry_run: bool, force: bool = False) -> dict:
    """Every ref still on the website. Website listings NOT in it are archived (never deleted); listings typed in the portal are never touched.
    A list that would archive more than half of them (and over MASS_ARCHIVE_MIN) is refused unless `force`: the usual cause is a developer
    sending one page of refs instead of all of them, and that must not hide most of the agency's listings from customers."""
    keep = set(refs)
    rows = []
    start = 0
    while True:
        page = (await db.table("listings").select("id, ref, status, source").eq("source", "website").neq("status", "archived")
                .order("id").range(start, start + 999).execute()).data or []
        rows += page
        if len(page) < 1000:
            break
        start += 1000
    gone = [r for r in rows if r["ref"] not in keep]
    known = {r["ref"] for r in rows}
    mass = len(gone) > MASS_ARCHIVE_MIN and len(gone) * 2 > len(rows)
    if mass and not force and not dry_run:
        raise FeedError(409, f"This would archive {len(gone)} of the {len(rows)} listings your website sent to Hooze. Check that you sent EVERY ref still on "
                             "your site, not just one page. If the site really removed them, send the same request again with ?force=true.")
    if not dry_run:
        for r in gone:
            # source_updated_at is NOT moved: the listing didn't change, it went missing. If it was left out by mistake, the next delivery
            # (with its usual updated_at) brings it straight back instead of being skipped as "older than Hooze's copy".
            await db.table("listings").update({"status": "archived", "status_changed_at": now.isoformat(), "source_status": "archived"}).eq("id", r["id"]).execute()
    unknown = [r for r in refs if r not in known]
    if unknown:                                               # maybe archived earlier, typed in the portal, or never sent: say which
        others = await _existing(db, unknown[:500])
        unknown = [r for r in unknown if r not in others or (others[r].get("source") == "website" and others[r].get("status") == "archived")]
    out = {"ok": True, "dry_run": dry_run, "received": len(refs), "archived": len(gone), "archived_refs": [r["ref"] for r in gone][:500],
           "still_listed": len(rows) - len(gone), "not_in_hooze": unknown[:200],
           "note": "Archived listings are hidden from customers, not deleted. Send one again to bring it back." if gone else ""}
    if mass and dry_run and not force:
        out["warning"] = f"Without ?dry_run this would be refused: it archives {len(gone)} of {len(rows)}. Add ?force=true if that is really right."
    return out


# ── delivery log + safe retries ───────────────────────────────────────────────
def request_hash(method: str, path: str, query: str, body: bytes) -> str:
    return hashlib.sha256(f"{method} {path}?{query}\n".encode() + body).hexdigest()


async def replay(db, idem: Optional[str], rhash: str) -> Optional[tuple[int, dict]]:
    if not idem:
        return None
    row = first(await db.table("listing_feed_log").select("*").eq("idempotency_key", idem).limit(1).execute())
    if not row:
        return None
    if row.get("request_hash") != rhash:
        raise FeedError(409, "This Idempotency-Key was already used for a different request. Use a new key for each new delivery.")
    return int(row["status_code"]), dict(row.get("response") or {})


async def log(db, *, key_id: Optional[str], action: str, status: int, resp: dict, idem: Optional[str], rhash: str, dry_run: bool, now: datetime) -> Optional[str]:
    errs = []
    for r in resp.get("results") or []:
        if r.get("result") == "failed":
            errs.append({"ref": r.get("ref"), "index": r.get("index"), "errors": r.get("errors", [])[:5]})
    row = {"key_id": key_id, "action": action, "idempotency_key": idem, "request_hash": rhash, "dry_run": dry_run, "status_code": status,
           "received": int(resp.get("received") or 0), "created": int(resp.get("created") or 0), "updated": int(resp.get("updated") or 0),
           "unchanged": int(resp.get("unchanged") or 0), "skipped": int(resp.get("skipped") or 0), "failed": int(resp.get("failed") or 0),
           "archived": int(resp.get("archived") or (1 if resp.get("result") == "archived" else 0)), "errors": errs[:50],
           "response": json.loads(json.dumps(resp, default=str))}
    try:
        out = (await db.table("listing_feed_log").insert(row).execute()).data[0]
    except Exception:
        return None                                            # a concurrent retry with the same Idempotency-Key already logged it
    try:
        await db.table("listing_feed_log").delete().lt("created_at", (now - timedelta(days=LOG_KEEP_DAYS)).isoformat()).execute()
    except Exception:
        pass
    return out["id"]


async def deliveries(db, limit: int = 20) -> list[dict]:
    rows = (await db.table("listing_feed_log").select("*").order("created_at", desc=True).limit(limit).execute()).data or []
    keep = ("id", "action", "dry_run", "status_code", "received", "created", "updated", "unchanged", "skipped", "failed", "archived", "errors", "created_at")
    out = []
    for r in rows:
        v = {k: r.get(k) for k in keep}
        resp = r.get("response") or {}
        v["photos"] = resp.get("photos")
        v["warnings"] = sum(len(x.get("warnings") or []) for x in resp.get("results") or [])
        v["error"] = resp.get("error")                       # why a refused request was turned away
        v["warning_samples"] = [{"ref": x.get("ref"), "warnings": (x.get("warnings") or [])[:3]} for x in resp.get("results") or [] if x.get("warnings")][:10]
        out.append(v)
    return out


def rate_ok(bucket: dict, key_id: str, now: float, per_minute: int = RATE_PER_MINUTE) -> tuple[bool, int]:
    hits = [t for t in bucket.get(key_id, []) if now - t < 60]
    if len(hits) >= per_minute:
        bucket[key_id] = hits
        return False, max(1, int(60 - (now - hits[0])) + 1)
    hits.append(now)
    bucket[key_id] = hits
    if len(bucket) > 10_000:
        bucket.clear()
    return True, 0


# ── photo copies ──────────────────────────────────────────────────────────────
async def copy_photos(c, tenant_id: str, listing_ids: list[str], *, log_id: Optional[str] = None, concurrency: int = 4) -> dict:
    """Download the website's photos for these listings and keep Hooze's own copy (public bucket, `<tenant>/<random>.<ext>`).
    Runs after the response has been sent. Never raises: failures are recorded on the delivery and in the event log."""
    from hooze.media.fetch import FetchError, fetch_public
    from hooze.media.processing import MediaError, process as process_media

    db = c.pdb.for_tenant(tenant_id)
    summary: dict[str, Any] = {"copied": 0, "failed": [], "retry_later": 0}
    if c.media is None:
        summary["note"] = "Photos are linked from your website: file storage isn't set up on this Hooze server yet."
        await _note_photos(db, log_id, summary)
        return summary
    sem = _photo_slots(c, concurrency)
    s = c.settings
    limits = {"max_image_mb": getattr(s, "media_max_image_mb", 15), "max_video_mb": getattr(s, "media_max_video_mb", 16), "max_px": getattr(s, "media_image_max_px", 1600)}
    max_bytes = int(max(limits["max_image_mb"], limits["max_video_mb"]) * 1024 * 1024)
    cache: dict[str, Any] = {}

    async def one(src: str, kind: str):
        if src in cache:
            return cache[src]
        async with sem:
            try:
                data, _ = await fetch_public(src, max_bytes=max_bytes, transport=getattr(c, "fetch_transport", None), resolve=getattr(c, "fetch_resolver", None))
                p = await asyncio.to_thread(process_media, data, **limits)       # re-encoding is CPU work: keep it off the event loop
                if p.kind not in ("image", "video"):
                    raise MediaError("it is not a photo or an MP4 video")
                url = await c.media.put(f"{tenant_id}/{secrets.token_hex(16)}.{p.ext}", p.data, p.content_type)
                cache[src] = ("ok", url, p.kind)
            except FetchError as e:
                cache[src] = ("permanent" if e.permanent else "later", str(e), kind)
            except MediaError as e:
                cache[src] = ("permanent", str(e), kind)
            except Exception as e:
                cache[src] = ("later", f"could not store the file ({type(e).__name__})", kind)
        return cache[src]

    for lid in listing_ids:
        try:
            row = first(await db.table("listings").select("id, ref, media").eq("id", lid).limit(1).execute())
            todo = [m for m in (row or {}).get("media") or [] if isinstance(m, dict) and m.get("pending") and m.get("source_url")]
            if not todo:
                continue
            got = {m["source_url"]: await one(m["source_url"], m.get("type", "image")) for m in todo}
            fresh = first(await db.table("listings").select("id, ref, media").eq("id", lid).limit(1).execute()) or row     # it may have changed meanwhile
            new_media = []
            for m in fresh.get("media") or []:
                r = got.get(m.get("source_url")) if isinstance(m, dict) and m.get("pending") else None
                if not r:
                    new_media.append(m); continue
                state, val, kind = r
                if state == "ok":
                    new_media.append({"type": kind, "url": val, "source_url": m["source_url"]})
                    summary["copied"] += 1
                elif state == "permanent" or int(m.get("tries") or 0) + 1 >= MEDIA_TRIES:
                    # kept as a record WITHOUT a link (never sent to a customer), so the same broken link isn't downloaded on every delivery
                    new_media.append({"type": m.get("type", "image"), "source_url": m["source_url"], "failed": True, "error": val[:200]})
                    summary["failed"].append({"ref": fresh.get("ref"), "url": m["source_url"][:300], "error": val})
                else:
                    new_media.append({**m, "tries": int(m.get("tries") or 0) + 1, "last_error": val})
                    summary["retry_later"] += 1
            await db.table("listings").update({"media": new_media}).eq("id", lid).execute()
        except Exception as e:
            await c.events.warn("LISTING_PHOTO_COPY_FAILED", tenant_id=tenant_id, listing_id=lid, error=str(e)[:200])
    summary["failed"] = summary["failed"][:100]
    await _note_photos(db, log_id, summary)
    if summary["failed"]:
        await c.events.info("LISTING_PHOTOS_SKIPPED", tenant_id=tenant_id, count=len(summary["failed"]), first=summary["failed"][0]["error"])
    return summary


def _photo_slots(c, n: int) -> asyncio.Semaphore:
    """ONE download limit for the whole server, not one per delivery: sixty deliveries at once must not mean hundreds of photos held in memory."""
    sem = getattr(c, "_photo_slots", None)
    if sem is None:
        sem = asyncio.Semaphore(n)
        setattr(c, "_photo_slots", sem)
    return sem


async def _note_photos(db, log_id: Optional[str], summary: dict) -> None:
    if not log_id:
        return
    try:
        row = first(await db.table("listing_feed_log").select("response").eq("id", log_id).limit(1).execute())
        resp = dict((row or {}).get("response") or {})
        resp["photos"] = {**(resp.get("photos") or {}), **summary}
        await db.table("listing_feed_log").update({"response": resp}).eq("id", log_id).execute()
    except Exception:
        pass


# ── the developer guide (with the agency's own values) ────────────────────────
def guide_markdown(sp: dict, *, endpoint_base: str, business: str) -> str:
    cats = sp.get("categories") or {}
    types = sp.get("types") or {}
    attrs = sp.get("attributes") or []
    ex_cat = next(iter(cats), "sale")
    ex_type = next(iter(types), "flat")
    num = [a for a in attrs if a["type"] == "number"][:2]
    ex_attrs = ",\n".join(f'      "{a["name"]}": {4 if i == 0 else 3}' for i, a in enumerate(num))
    lines = [
        f"# Sending {business or 'the agency'}'s listings to Hooze",
        "",
        f"Hooze AI answers this agency's customers on WhatsApp using its live {sp.get('noun', 'listing')} list. This guide is for the developer of the agency's website: "
        "send each listing to Hooze from your server, and the assistant and the agency's team see it straight away.",
        "",
        "## 1. Your key",
        "",
        "The agency gives you a key that starts with `hzl_`. Keep it on your server (an environment variable), never in a web page or app: anyone with it "
        "can change this agency's listings. Send it on every request:",
        "",
        "```",
        "Authorization: Bearer hzl_...",
        "Content-Type: application/json",
        "```",
        "",
        f"Check it works: `GET {endpoint_base}/v1/ingest/ping` answers `{{\"ok\": true}}` with the agency's name.",
        "",
        "## 2. Send listings",
        "",
        f"`POST {endpoint_base}/v1/ingest/listings` with up to {MAX_ITEMS} listings per request. Send a listing when it is created or changes, "
        "or send all of them on a schedule (for example every night). Listings are matched by your `ref`: a new ref creates a listing, a known one updates it. "
        "A field you leave out keeps its value; send `null` to clear it.",
        "",
        "```json",
        "{",
        '  "listings": [',
        "    {",
        '      "ref": "WEB-10293",',
        '      "updated_at": "2026-12-06T10:15:00Z",',
        '      "title": "4 Bedroom Semi-Detached Duplex with BQ",',
        '      "description": "Newly built, fitted kitchen, 24-hour power.",',
        f'      "category": "{ex_cat}",',
        f'      "type": "{ex_type}",',
        '      "status": "available",',
        '      "price": 185000000,',
        f'      "currency": "{sp.get("currency") or "NGN"}",',
        '      "price_period": "total",',
        '      "location": "Lekki Phase 1",',
        '      "city": "Lagos",',
        *([ex_attrs + ","] if ex_attrs else []),
        '      "features": ["swimming pool", "bq"],',
        '      "images": ["https://your-site.example/img/10293-1.jpg", "https://your-site.example/img/10293-2.jpg"],',
        '      "url": "https://your-site.example/listings/10293"',
        "    }",
        "  ]",
        "}",
        "```",
        "",
        "Add `?dry_run=true` to check a request without saving anything.",
        "",
        "## 3. The fields",
        "",
        "| Field | Required | What to send |",
        "|---|---|---|",
        "| `ref` | always | Your own unique id for the listing. It must never change. |",
        "| `updated_at` | recommended | When the listing last changed on your site (ISO 8601 or unix seconds). Hooze ignores a copy older than the one it has. |",
        "| `title` | new listings | Up to 300 characters. |",
        "| `description` | | Plain text or HTML (tags are removed). |",
        f"| `category` | new listings | {', '.join(f'`{k}`' for k in cats) or 'as agreed with the agency'}. |",
        f"| `type` | | {', '.join(f'`{k}`' for k in types) or 'as agreed with the agency'}. Two words are fine: `semi-detached duplex`. |",
        "| `status` | | `available` (default), `unavailable`, `reserved`, `sold`, `rented` or `archived`. |",
        "| `price` | | In the main unit (naira, not kobo): `185000000`. `null` means price on request. |",
        f"| `currency` | | 3 letters, default `{sp.get('currency') or 'NGN'}`. |",
        "| `price_period` | | `total` (a sale), `year`, `month`, `week` or `night`. |",
        "| `location` | | The area or neighbourhood, e.g. `Lekki Phase 1`. |",
        "| `city` | | e.g. `Lagos`. |",
    ]
    for a in attrs:
        what = {"number": "a number", "enum": "one of " + ", ".join(f"`{v}`" for v in a["values"])}.get(a["type"], "text")
        lines.append(f"| `{a['name']}` | | {a['label']}: {what}." + ("" if a["public"] else " Team only: never shown to customers.") + " |")
    lines += [
        "| `features` | | A list, e.g. `[\"swimming pool\", \"bq\"]`. |",
        f"| `images` | | Up to {MAX_MEDIA} `https://` links, first photo first. Hooze downloads and keeps its own copy, so the links must be public. |",
        "| `videos` | | `https://` links to MP4 files under 16 MB. |",
        "| `url` | | The listing's page on your site. |",
        "| `internal_notes` | | For the agency's team only. Never shown to customers or the assistant. |",
        "",
        "Details like bedrooms can go at the top level (as above) or inside `\"attributes\": {...}`.",
        "",
        "## 4. Remove listings",
        "",
        f"- One listing: `DELETE {endpoint_base}/v1/ingest/listings/{{ref}}`, or send it with `\"status\": \"archived\"`.",
        f"- Everything that left your site: after sending all your listings, `POST {endpoint_base}/v1/ingest/listings/complete` with "
        "`{\"refs\": [every ref still on your site]}`. Listings that came from your site and aren't in the list are archived. Try it with `?dry_run=true` first. "
        f"A list that would archive more than half of them (and more than {MASS_ARCHIVE_MIN}) is refused with 409 unless you add `?force=true`: "
        "it usually means only one page of refs was sent. An empty list is always refused.",
        "",
        "Nothing is ever deleted. An archived listing is hidden from customers; send it again to bring it back (after a `DELETE`, its `updated_at` "
        "must be later than the time of the `DELETE`, or leave `updated_at` out).",
        "",
        "If the agency's team changes a listing's status in Hooze (for example marks it sold), Hooze keeps the team's status until the status on "
        "your website changes. The answer then carries a warning for that listing, so you can see why.",
        "",
        "Photos are copied in the background after Hooze answers. A photo that can't be downloaded (not public, not https, not a photo, over 16 MB) "
        "is listed in the agency's delivery history. Fix it and send it under a new link (for example add `?v=2`).",
        "",
        "## 5. Answers and errors",
        "",
        "The answer lists every listing as `created`, `updated`, `unchanged`, `skipped` (older than Hooze's copy) or `failed` with the reason, "
        "plus warnings (for example an unknown field name). One bad listing does not stop the others.",
        "",
        "| HTTP | Meaning |",
        "|---|---|",
        "| 200 | Done. Check each listing's `result`. |",
        "| 400 | The body isn't valid JSON or has no `listings` list. |",
        "| 401 | Missing, wrong or revoked key. |",
        "| 403 | The agency's Hooze account is suspended. |",
        "| 409 | An `Idempotency-Key` reused for a different request, a `complete` list that would archive most listings (see above), "
        "or the agency's assistant isn't set up for listings yet. |",
        "| 413 | Too big: at most 200 listings or 5 MB per request. |",
        "| 422 | Every listing in the request failed. |",
        "| 429 | More than 60 requests a minute. Wait for the seconds in `Retry-After`. |",
        "| 503 | Hooze is being updated. Try again in a few minutes. |",
        "",
        "To retry safely after a network error, send an `Idempotency-Key` header (any unique string, e.g. a UUID) and reuse it for the retry: "
        "Hooze answers a repeat with the first result instead of doing the work twice.",
        "",
        f"The machine-readable schema is at `{endpoint_base}/v1/ingest/schema`.",
        "",
        "## Examples",
        "",
        "curl:",
        "",
        "```bash",
        f"curl -X POST {endpoint_base}/v1/ingest/listings \\",
        "  -H \"Authorization: Bearer $HOOZE_KEY\" -H \"Content-Type: application/json\" \\",
        "  -d '{\"listings\": [{\"ref\": \"WEB-1\", \"title\": \"2 Bedroom Flat\", \"category\": \"" + ex_cat + "\", \"price\": 3500000}]}'",
        "```",
        "",
        "PHP:",
        "",
        "```php",
        f"$ch = curl_init('{endpoint_base}/v1/ingest/listings');",
        "curl_setopt_array($ch, [CURLOPT_POST => true, CURLOPT_RETURNTRANSFER => true,",
        "  CURLOPT_HTTPHEADER => ['Authorization: Bearer ' . getenv('HOOZE_KEY'), 'Content-Type: application/json'],",
        "  CURLOPT_POSTFIELDS => json_encode(['listings' => $listings])]);",
        "$result = json_decode(curl_exec($ch), true);",
        "```",
        "",
        "Node.js:",
        "",
        "```js",
        f"const r = await fetch('{endpoint_base}/v1/ingest/listings', {{",
        "  method: 'POST',",
        "  headers: { Authorization: `Bearer ${process.env.HOOZE_KEY}`, 'Content-Type': 'application/json' },",
        "  body: JSON.stringify({ listings }),",
        "});",
        "const result = await r.json();",
        "```",
    ]
    return "\n".join(lines) + "\n"
