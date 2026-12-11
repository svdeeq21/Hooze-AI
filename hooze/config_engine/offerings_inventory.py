"""Offerings as an inventory: the structured property search for agencies whose properties are typed into their configuration.

Why (demo review, Dec 2026): the demo agencies keep their properties as configuration offerings, not in the listings table. Offerings only
became search records, so the assistant saw the five that read most like the customer's words, mixed with FAQs, never the whole list:
it told a ₦300m buyer "we don't have a terrace for sale" without mentioning the ₦250m duplex it did have, showed a renter a flat for
sale, and offered to "explore nearby areas" it had nothing in. Properties are now turned into listing records here, and the SAME
matching engine as live listings (capabilities/listings.py + recommend.py) runs over them in memory: rent or sale, area, budget and
bedrooms are hard requirements, and "nothing fits" comes with the closest real options.

Which offerings qualify is decided by the DATA, never by the industry field: most of them must be kinds a preset knows (flats, duplexes,
land...). `inventory.match_offerings` forces it on (True) or off (False). Everything here is a pure function of the configuration.
"""
from __future__ import annotations
import math, re
from typing import Any, Optional

from hooze.capabilities.knowledge import is_internal_key
from hooze.capabilities.listings import NUM_WORDS, Inv, _norm, _num, _truthy, find_terms, type_groups_in
from hooze.config_engine.presets import PRESETS

MAX_OFFERING_ITEMS = 400            # beyond this a catalogue belongs in the listings table (portal), not in the prompt-side memory
SOURCE = "offerings"

_LOCATION_KEYS = {"location", "address", "area", "neighbourhood", "neighborhood", "property location", "district", "estate location"}
_CITY_KEYS = {"city", "state", "town"}
_CATEGORY_KEY = re.compile(r"\b(transaction|listing type|offer type|category|sale or rent|purpose|let or sale)\b")
_TYPE_KEY = re.compile(r"\b(property type|type|kind|building type|house type)\b")
_REF_KEY = re.compile(r"\b(reference|ref|property ref|listing id|property id|ref no|reference number)\b")
_FEATURE_KEY = re.compile(r"\b(features?|amenit(y|ies)|facilit(y|ies)|security|power|extras?)\b")
# not facts about the property, or already shown another way: never repeated on the card
_SKIP_KEY = re.compile(r"\b(availability|available|listing source|source|listing url|url|link|website|price|asking price|status)\b")
_CHARGES = re.compile(r"\b(fee|fees|charge|charges|deposit|caution|legal|agency|service|instal|install|plan|negotiable|additional|diesel|excluding|plus)\b", re.I)
_PERIODS = [("night", r"\b(per night|nightly|a night|/night)\b"), ("week", r"\b(per week|weekly|a week|/week)\b"),
            ("month", r"\b(per month|monthly|a month|/month|/mo)\b"), ("year", r"\b(per annum|p\.?a\.?|per year|yearly|annual|annually|a year|/year|/yr)\b")]


def _key(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(k).lower()).strip()


def _label(k: str) -> str:
    k = str(k).strip()
    if "_" in k or k.islower():
        k = k.replace("_", " ").strip()
        k = k[:1].upper() + k[1:]
    return k


def _singular(text: str) -> str:
    """'Rentals', 'Sales', 'Apartments' -> their singular, so 'Furnished Properties and Rentals' says rent (category detection only)."""
    return re.sub(r"\b([a-z]{3,}?)s\b", r"\1", _norm(text))


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def inventory_for(bc) -> Optional[dict]:
    """The inventory vocabulary to search this client's offerings with, or None if they aren't an inventory a preset (or the client's own
    vocabulary) understands. The client's own `inventory` wins when it has item types; otherwise the preset most of the offerings fit."""
    inv_cfg = bc.inventory
    if bc.sales_process.goal != "consult_and_book" or inv_cfg.source == "listings" or inv_cfg.match_offerings is False:
        return None
    offerings = [o for o in bc.offerings if (o.name or "").strip()]
    if not offerings or len(offerings) > MAX_OFFERING_ITEMS:
        return None
    candidates: list[dict] = []
    if inv_cfg.item_types:
        candidates.append(inv_cfg.model_dump(exclude={"source", "match_offerings"}))
    candidates += [p["inventory"].model_dump(exclude={"source", "match_offerings"}) for p in PRESETS.values()]
    for c in candidates:
        typed = sum(1 for o in offerings if find_terms(_type_text(o), c.get("item_types") or {}))
        if inv_cfg.match_offerings or typed >= max(1, math.ceil(0.6 * len(offerings))):
            return c
    return None


def _type_text(o) -> str:
    kinds = [v for k, v in (o.details or {}).items() if _TYPE_KEY.search(_key(k)) and isinstance(v, str)]
    return " ".join([o.name or "", *kinds])


def _category(o, inv: Inv) -> Optional[str]:
    """Rent / sale / shortlet: the transaction detail first, then the offering's category, the price note, the name, the detail NAMES
    ("rent_per_annum")."""
    details = o.details or {}
    sources = [" ".join(str(v) for k, v in details.items() if _CATEGORY_KEY.search(_key(k))), o.category or "", o.price_note or "", o.name or "",
               " ".join(_key(k) for k in details)]
    for text in sources:
        found = find_terms(_singular(text), inv.categories) if text else []
        if len(found) == 1:
            return found[0]
    return None


def _period(o, category: Optional[str]) -> Optional[str]:
    text = " ".join([o.price_note or "", *(f"{k} {v}" for k, v in (o.details or {}).items() if "rent" in _key(k) or "price" in _key(k))]).lower()
    for period, rx in _PERIODS:
        if re.search(rx, text):
            return period
    return {"rent": "year", "shortlet": "night"}.get(category or "")        # Nigerian rent is quoted by the year unless it says otherwise


def _attr_for_key(k: str, inv: Inv) -> Optional[dict]:
    kn = _key(k)
    for a in inv.attributes:
        names = {_key(a.get("name") or ""), _key(a.get("label") or ""), *(_key(w) for w in a.get("keys") or []),
                 *(_key(w) for w in a.get("words") or [] if len(_key(w).split()) > 1 or _key(w) == _key(a.get("name") or ""))}
        if kn in names or kn.rstrip("s") in names or (kn.endswith("s") and kn[:-1] in names):
            return a
    return None


def offering_to_listing(o, inv: Inv, currency: str, *, oid: str) -> dict:
    """One configured offering as a listing record (the shape of the `listings` table), in memory. Internal details never get in."""
    details = {k: v for k, v in (o.details or {}).items() if not is_internal_key(k) and v not in (None, "", [])}
    used: set[str] = set()
    location = city = None
    for k, v in details.items():
        kn = _key(k)
        if location is None and (kn in _LOCATION_KEYS or kn.endswith(" location")):
            location, _ = str(v).strip(), used.add(k)
        elif city is None and kn in _CITY_KEYS:
            city, _ = str(v).strip(), used.add(k)
    category = _category(o, inv)
    type_detail = next((str(v) for k, v in details.items() if _TYPE_KEY.search(_key(k)) and type_groups_in(str(v), inv)), None)
    for k in details:
        if _CATEGORY_KEY.search(_key(k)) or (_TYPE_KEY.search(_key(k)) and type_detail is not None and str(details[k]) == type_detail):
            used.add(k)
    groups = type_groups_in(o.name or "", inv) or (type_groups_in(type_detail, inv) if type_detail else []) or type_groups_in(o.description or "", inv)
    item_type = groups[0][0] if groups else None          # the specific word: "Terraced Duplex" is a terrace, "Detached Duplex" detached
    attributes: dict[str, Any] = {}
    if type_detail:
        attributes["type_detail"] = type_detail
    for k, v in details.items():
        a = _attr_for_key(k, inv)
        if a and a["name"] not in attributes and (a.get("type") != "number" or _num(v) is not None):
            attributes[a["name"]] = str(v).strip()
            used.add(k)
    # "Lekki 3-Bedroom Apartment", "Four bedroom terrace": a size said in the name (or description) when no detail gives it
    for a in inv.attributes:
        if a.get("type") != "number" or a["name"] in attributes or not a.get("words"):
            continue
        words = "|".join(re.escape(_norm(w)) for w in sorted(a["words"], key=len, reverse=True))
        rx = re.compile(r"\b(\d{1,2}|" + "|".join(k for k in NUM_WORDS if k != "a") + r")\s*[- ]?\s*(?:" + words + r")\b")
        for text in (o.name or "", o.description or ""):
            mm = rx.search(_norm(text))
            if mm:
                attributes[a["name"]] = mm.group(1) if mm.group(1).isdigit() else str(NUM_WORDS[mm.group(1)])
                break
    ref = next((str(v).strip() for k, v in details.items() if _REF_KEY.search(_key(k))), None)
    used |= {k for k in details if _REF_KEY.search(_key(k))}
    # features: words in the name, description and feature-like details; a detail NAMED after a feature counts when it says yes ("Swimming pool: Yes")
    feat_text = " ".join([o.name or "", o.description or "", *(str(v) for k, v in details.items() if _FEATURE_KEY.search(_key(k)))])
    feats = find_terms(feat_text, inv.features)
    for k, v in details.items():
        if _truthy(v) and _norm(v) not in {"no", "none", "not available", "not included"}:
            feats += [f for f in find_terms(_key(k), inv.features) if f not in feats]
    facts: list[str] = []
    price = o.price_minor
    for k, v in details.items():
        if k in used or _SKIP_KEY.search(_key(k)) and not _FEATURE_KEY.search(_key(k)):
            continue
        n = _num(v)
        if price is not None and n is not None and ("rent" in _key(k) or "price" in _key(k)) and round(n * 100) == price:
            continue                                     # "Annual rent: ₦20,000,000" says the price again
        facts.append(f"{_label(k)}: {str(v).strip()}")
    if o.price_note and _CHARGES.search(o.price_note):
        facts.append(f"Price details: {o.price_note.strip()}")
    return {"id": oid, "ref": ref or ("CFG-" + _slug(o.name))[:80], "title": o.name.strip(), "description": (o.description or "").strip(),
            "category": category, "item_type": item_type, "status": "available", "price_minor": price, "currency": currency,
            "price_period": _period(o, category) if price is not None else None, "location": location, "city": city,
            "attributes": attributes, "features": feats, "facts": facts,
            "media": [{"type": _media_type(u), "url": u} for u in o.media or [] if u], "url": o.url or None, "updated_at": None,
            "virtual": True}


def _media_type(url: str) -> str:
    from hooze.config_engine.compiler import media_type
    return media_type(url)


def offerings_listings_caps(bc, currency: Optional[str] = None) -> Optional[dict]:
    """The `listings` capability config that searches this client's offerings, or None if they don't qualify."""
    inv_cfg = inventory_for(bc)
    if inv_cfg is None:
        return None
    cur = currency or bc.identity.currency or "NGN"
    inv = Inv.from_config(inv_cfg, cur)
    items, used = [], set()
    for o in bc.offerings:
        if not (o.name or "").strip():
            continue
        oid, n = "cfg:" + _slug(o.name), 2
        while oid in used:
            oid, n = f"cfg:{_slug(o.name)}-{n}", n + 1
        used.add(oid)
        items.append(offering_to_listing(o, inv, cur, oid=oid))
    return {**inv_cfg, "max_media": 4, "source": SOURCE, "items": items}
