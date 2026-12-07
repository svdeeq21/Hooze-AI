"""Listings: structured matching over the tenant's live inventory (the `listings` table), with conversation memory.

Why this exists (audit HZ-004, AI §4): semantic search alone cannot honour hard requirements. A buyer was shown a rental and a renter a
₦95m sale, and "Port Harcourt" matched an Abuja listing because "airport" contains "port". So, for tenants whose inventory lives in
the listings table (inventory.source = "listings"):

  1. WHAT THE CUSTOMER WANTS is kept as structured requirements on the contact (category, type, area, budget, configured attributes,
     features), split into MUST-haves and NICE-to-haves. Each message updates them deterministically ("3 bed", "around Ajah",
     "something bigger", "cheaper", "₦5m"), the model can correct them with `update_requirements`, and the qualification slots
     (budget / area / purpose) are kept in step so nothing is asked twice.
  2. MATCHING IS CODE, NOT PROSE. Every candidate is compared field by field and labelled EXACT (all must-haves met), CLOSE
     (a near miss: nearby area, one bedroom short, up to `price_tolerance` over budget, another type) or not shown at all
     (wrong category, unavailable, far off). The model receives the comparison sentence; it never computes it.
  3. NOTHING IS INVENTED. Listing text in the prompt is only what the record holds; staff-only attributes and internal notes are never in
     the prompt or on a card; a question about a detail that is not on file is answered "I'll confirm with the team".
  4. CONTEXT IS REMEMBERED. The last options shown (in order), the one being discussed and the ones the customer rejected are stored, so
     "the second one", "how much is that?", "does it have parking?", "can I inspect it tomorrow?", "forget the first property",
     "something bigger", "what about Ajah?" resolve to the right record.
  5. AVAILABILITY IS LIVE. Candidates are read on every turn (status = available), so a property marked reserved/sold in the portal is
     never offered again, and if the customer asks about one that just went off the market they are told so.

Nothing here is real-estate specific: the words, attributes, categories and nearby areas come from `inventory` in the business
configuration (see config_engine/presets.py for the real-estate preset).
"""
from __future__ import annotations
import re, time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from hooze.capabilities.base import Capability, register
from hooze.capabilities.qualification import normalize_money
from hooze.payments.base import fmt_money
from hooze.runtime import guards
from hooze.runtime.actions import Tool
from hooze.runtime.models import ToolResult

NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "single": 1, "a": 1}
ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "last": -1}
ANY_WORDS = {"any", "anything", "either", "any one", "anyone", "no preference", "doesn't matter", "doesnt matter", "not fussy", "open", "whatever", "any area", "anywhere"}
NEGATIVE = {"", "no", "none", "n/a", "na", "nil", "false", "0", "not available", "unknown", "-"}
NOUNS = r"(?:one|option|property|properties|listing|house|home|flat|apartment|place|unit|plot|land|duplex|terrace)"
MONEY_CUE = re.compile(r"(₦|\bngn\b|\bnaira\b|\bbudget\b|\bafford\b|\bunder\b|\bbelow\b|\bup to\b|\bmax(?:imum)?\b|\bnot more than\b|\bless than\b|\bwithin\b|"
                       r"\d\s*(?:k|m|mn|million|bn|billion)\b|\bn\s?\d)", re.I)
BIGGER = re.compile(r"\b(bigger|larger|more (?:rooms|bedrooms|space)|extra (?:room|bedroom)|something big)\b", re.I)
CHEAPER = re.compile(r"\b(cheaper|less expensive|lower (?:price|budget)|more affordable|too (?:expensive|pricey|much|high))\b", re.I)
RESET = re.compile(r"\b(start (?:over|again)|forget (?:everything|all that)|new search|from scratch)\b", re.I)
REJECT = re.compile(r"\b(forget|remove|drop|skip|scrap|not interested in|don'?t (?:want|like)|no to|cancel|not (?:that|the)|exclude)\b", re.I)
MUST = re.compile(r"\b(must|need|needs|have to|has to|required|essential|non-negotiable|a must)\b", re.I)
QUESTION = re.compile(r"\?|^\s*(does|do|is|are|has|have|can|could|what|how|which|when|where|will|any)\b", re.I)
REF_Q = re.compile(r"\b(does|is|has|was) (it|that|this|the \w+ one)\b|\b(that|this) one\b", re.I)
FOCUS_WORDS = re.compile(r"\b(it|that|this|that one|this one|that property|this property|that house|that flat|that place|the property|the house|the flat)\b", re.I)


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "").strip().lower())


def _has_word(text: str, phrase: str) -> bool:
    """Whole-word / whole-phrase match. NEVER a substring test ("port" must not match "airport")."""
    return bool(phrase) and re.search(r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])", text) is not None


def _num(v: Any) -> Optional[float]:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.search(r"-?\d+(?:\.\d+)?", str(v or "").replace(",", ""))
    return float(m.group()) if m else None


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return _norm(v) not in NEGATIVE


# ── inventory settings (compiled into the capability config) ───────────────────
@dataclass
class Inv:
    noun: str = "listing"
    categories: dict = field(default_factory=dict)
    item_types: dict = field(default_factory=dict)
    attributes: list = field(default_factory=list)
    features: dict = field(default_factory=dict)
    nearby: dict = field(default_factory=dict)
    price_tolerance: float = 0.15
    currency: str = "NGN"

    @classmethod
    def from_config(cls, c: dict, currency: str) -> "Inv":
        return cls(noun=c.get("noun") or "listing", categories=c.get("categories") or {}, item_types=c.get("item_types") or {},
                   attributes=c.get("attributes") or [], features=c.get("features") or {}, nearby={_norm(k): [_norm(x) for x in v] for k, v in (c.get("nearby") or {}).items()},
                   price_tolerance=float(c.get("price_tolerance", 0.15)), currency=currency)

    def attr(self, name: str) -> Optional[dict]:
        return next((a for a in self.attributes if a.get("name") == name), None)

    def public_attrs(self) -> list[dict]:
        return [a for a in self.attributes if a.get("public", True)]

    def canon(self, table: dict, word: str) -> Optional[str]:
        w = _norm(word)
        for k, words in table.items():
            if w == _norm(k) or w in {_norm(x) for x in words}:
                return k
        return None


def find_terms(text: str, table: dict) -> list[str]:
    """Canonical keys of `table` whose words occur in text, longest phrase first (so "semi detached" wins over "detached")."""
    t, found, spans = _norm(text), [], []
    pairs = sorted(((w, k) for k, ws in table.items() for w in [k, *ws]), key=lambda p: -len(p[0]))
    for w, k in pairs:
        for m in re.finditer(r"(?<![a-z0-9])" + re.escape(_norm(w)) + r"(?![a-z0-9])", t):
            if any(a < m.end() and m.start() < b for a, b in spans):
                continue
            spans.append((m.start(), m.end()))
            if k not in found:
                found.append(k)
    return found


# ── requirements ───────────────────────────────────────────────────────────────
def empty_req() -> dict:
    return {"category": None, "item_types": [], "locations": [], "max_price_minor": None, "attrs": {}, "features": [], "must": [], "excluded_types": []}


def describe_req(req: dict, inv: Inv) -> str:
    bits = []
    if req.get("category"):
        bits.append(req["category"])
    if req.get("item_types"):
        bits.append(" or ".join(req["item_types"]))
    for name, cond in (req.get("attrs") or {}).items():
        a = inv.attr(name) or {"label": name}
        label = (a.get("label") or name).lower()
        if a.get("type") == "number":
            op = {"min": "at least", "max": "at most"}.get(a.get("match"), "")
            bits.append(f"{op} {int(cond['value']) if float(cond['value']).is_integer() else cond['value']} {label}".strip())
        else:
            bits.append(f"{label}: {cond['value']}" if cond.get("value") not in (True, None) else label)
    if req.get("locations"):
        bits.append("in " + " or ".join(l.title() for l in req["locations"]))
    if req.get("max_price_minor"):
        bits.append("up to " + fmt_money(req["max_price_minor"], inv.currency))
    must_f = [f for f in req.get("features") or [] if f"feature:{f}" in (req.get("must") or [])]
    nice_f = [f for f in req.get("features") or [] if f not in must_f]
    if must_f:
        bits.append("must have " + ", ".join(must_f))
    if nice_f:
        bits.append("would like " + ", ".join(nice_f))
    return " · ".join(bits)


def has_criteria(req: dict) -> bool:
    return any([req.get("category"), req.get("item_types"), req.get("locations"), req.get("max_price_minor"), req.get("attrs"), req.get("features")])


@dataclass
class Parsed:
    changed: list = field(default_factory=list)       # human-readable list of what changed this message
    ordinal: Optional[int] = None                     # "the second one" -> 2 ; "the last" -> -1
    reject: bool = False
    about_focus: bool = False                         # a question about the property being discussed
    asked_attrs: list = field(default_factory=list)   # attribute / feature names the customer asked about
    reset: bool = False
    bigger: bool = False
    cheaper: bool = False


def parse_message(text: str, inv: Inv, locations_vocab: set, req: dict) -> Parsed:
    """Update `req` IN PLACE from one customer message. Deterministic and conservative: it only acts on words it recognises."""
    p, t = Parsed(), _norm(text)
    if not t:
        return p
    is_q = bool(QUESTION.search(text or ""))
    if RESET.search(t):
        req.clear(); req.update(empty_req()); p.reset = True; p.changed.append("cleared")
    # ordinal / reference to a shown option
    m = re.search(r"\b(?:the\s+)(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|last)\b(?!\s+(?:time|thing|step|week|month|year|day|of)\b)(?:\s+" + NOUNS + r")?", t) or \
        re.search(r"\b(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|last)\s+" + NOUNS + r"\b", t)
    if m:
        p.ordinal = ORDINALS[m.group(1)]
    else:
        m2 = re.search(r"\b(?:number|no\.?|option|#)\s*([1-9])\b", t)
        if m2:
            p.ordinal = int(m2.group(1))
    if REJECT.search(t) and (p.ordinal is not None or FOCUS_WORDS.search(t)):
        p.reject = True
    # "Is it close to Ikoyi?" / "does the second one have parking?" ask ABOUT a record; they don't change what the customer wants
    ref_q = is_q and (p.ordinal is not None or REF_Q.search(t) is not None)
    # category
    cats = find_terms(t, inv.categories)
    if len(cats) == 1 and cats[0] != req.get("category") and not ref_q:
        req["category"] = cats[0]; p.changed.append(f"category={cats[0]}")
    # item types
    types = find_terms(t, inv.item_types)
    if types and not p.reject and not ref_q:
        if REJECT.search(t) and p.ordinal is None:            # "no duplex please"
            req["excluded_types"] = sorted(set((req.get("excluded_types") or []) + types))
            req["item_types"] = [x for x in req.get("item_types") or [] if x not in types]
        elif not is_q or re.search(r"\b(want|looking|need|prefer|interested|rather|instead|actually)\b", t):
            if set(types) != set(req.get("item_types") or []):
                req["item_types"] = types; p.changed.append("type=" + "/".join(types))
    # numeric attributes: "3 bed", "three-bedroom", "4br"
    for a in inv.attributes:
        if a.get("type") != "number" or not a.get("words"):
            continue
        words = "|".join(re.escape(_norm(w)) for w in sorted(a["words"], key=len, reverse=True))
        mm = re.search(r"\b(\d{1,2}|" + "|".join(k for k in NUM_WORDS if k != "a") + r")\s*[- ]?\s*(?:" + words + r")\b", t)
        if mm:
            v = float(mm.group(1)) if mm.group(1).isdigit() else float(NUM_WORDS[mm.group(1)])
            cur = (req.get("attrs") or {}).get(a["name"], {}).get("value")
            if not ref_q and v != cur:
                req.setdefault("attrs", {})[a["name"]] = {"value": v}; p.changed.append(f"{a['name']}={v:g}")
    # "something bigger": one more than now (or than the property being discussed — resolved by the caller)
    if BIGGER.search(t):
        p.bigger = True
    if CHEAPER.search(t):
        p.cheaper = True
    # budget — only with a money cue, so "3 bedroom" or "phase 1" is never read as an amount
    if MONEY_CUE.search(text or "") and not (is_q and re.search(r"\bhow much\b", t)):
        amount = normalize_money(text)
        if amount and amount >= 1000:
            minor = int(amount) * 100
            if minor != req.get("max_price_minor"):
                req["max_price_minor"] = minor; p.changed.append(f"budget={amount}")
    # locations (known vocabulary only: the tenant's own listing areas + configured nearby map)
    locs = [l for l in sorted(locations_vocab, key=len, reverse=True) if _has_word(t, l)]
    kept: list[str] = []
    for l in locs:                                            # "lekki phase 1" makes the bare "lekki" inside it redundant
        if not any(l != k and _has_word(k, l) for k in kept):
            kept.append(l)
    if kept and not p.reject and not ref_q:
        if any(w in t for w in (" or ", " and ", "also", "as well")) and req.get("locations") and not re.search(r"\b(instead|rather|actually|what about|how about)\b", t):
            new = list(dict.fromkeys([*(req.get("locations") or []), *kept]))
        else:
            new = kept
        if new != req.get("locations"):
            req["locations"] = new; p.changed.append("area=" + "/".join(new))
    # features + attribute questions
    feats = find_terms(t, inv.features)
    attr_hits = [a["name"] for a in inv.public_attrs() if a.get("type") != "number" and any(_has_word(t, _norm(w)) for w in a.get("words") or [])]
    if is_q:
        p.asked_attrs = list(dict.fromkeys(attr_hits + feats))
    elif feats and not p.reject:
        cur = list(req.get("features") or [])
        add = [f for f in feats if f not in cur]
        if add:
            req["features"] = cur + add; p.changed.append("features+=" + ",".join(add))
        if MUST.search(t):
            req["must"] = sorted(set((req.get("must") or []) + [f"feature:{f}" for f in feats]))
    if is_q and (FOCUS_WORDS.search(t) or p.ordinal is not None or p.asked_attrs or re.search(r"\b(how much|price|cost|inspect|view|visit|see it)\b", t)):
        p.about_focus = True
    return p


# ── matching ───────────────────────────────────────────────────────────────────
@dataclass
class Match:
    listing: dict
    level: str                         # exact | close | none
    diffs: list = field(default_factory=list)      # how it differs from a MUST (customer-facing wording)
    missing_nice: list = field(default_factory=list)
    has_nice: list = field(default_factory=list)
    score: float = 0.0


def _loc_text(l: dict) -> str:
    return _norm(f"{l.get('location') or ''} {l.get('city') or ''}")


def evaluate(l: dict, req: dict, inv: Inv) -> Match:
    m = Match(l, "exact")
    if l.get("status", "available") != "available":
        m.level = "none"; return m
    cat = req.get("category")
    if cat and l.get("category") and l["category"] != cat:
        m.level = "none"; return m                              # a renter is never shown a sale, and vice versa (HZ-004)
    if cat and not l.get("category"):
        m.diffs.append(f"its listing doesn't say whether it's for {cat}")
    # price
    mx, price = req.get("max_price_minor"), l.get("price_minor")
    if mx:
        if price is None:
            m.diffs.append("price on request")
        elif price > mx * (1 + inv.price_tolerance):
            m.level = "none"; return m
        elif price > mx:
            pct = round((price - mx) * 100 / mx)
            m.diffs.append(f"{fmt_money(price, inv.currency)} is about {max(pct, 1)}% above the {fmt_money(mx, inv.currency)} budget")
        else:
            m.score += 1 - (price / mx) * 0.2
    # location
    locs = req.get("locations") or []
    if locs:
        lt = _loc_text(l)
        if any(_has_word(lt, x) for x in locs):
            m.score += 2
        else:
            near = next((x for x in locs for n in inv.nearby.get(x, []) if _has_word(lt, n)), None)
            if near:
                m.diffs.append(f"it's in {(l.get('location') or l.get('city') or '').strip()}, close to {near.title()} rather than in it")
            else:
                m.level = "none"; return m
    # type
    types = req.get("item_types") or []
    if l.get("item_type") in (req.get("excluded_types") or []):
        m.level = "none"; return m
    if types and l.get("item_type") and l["item_type"] not in types:
        m.diffs.append(f"it's a {l['item_type']}, not a {' or '.join(types)}")
    # configured attributes
    attrs = l.get("attributes") or {}
    for name, cond in (req.get("attrs") or {}).items():
        a = inv.attr(name) or {"name": name, "type": "text"}
        label = (a.get("label") or name).lower()
        have = attrs.get(name)
        if a.get("type") == "number":
            want, got = float(cond["value"]), _num(have)
            if got is None:
                m.diffs.append(f"{label} not on file"); continue
            short = (want - got) if a.get("match", "exact") == "min" else (got - want) if a.get("match") == "max" else abs(got - want)
            if short <= 0:
                m.score += 0.5
            elif short <= float(a.get("tolerance") or 0):
                m.diffs.append(f"{got:g} {label} (asked for {want:g}{'+' if a.get('match') == 'min' else ''})")
            else:
                m.level = "none"; return m
        else:
            want = cond.get("value")
            if want in (True, None):
                if not _truthy(have):
                    m.diffs.append(f"no {label} on file")
            elif _norm(have) != _norm(want):
                m.diffs.append(f"{label}: {have or 'not on file'} (asked for {want})")
    # features: must-haves are requirements, the rest are preferences
    lf = {_norm(f) for f in (l.get("features") or [])}
    for f in req.get("features") or []:
        present = f in lf or any(_norm(w) in lf for w in inv.features.get(f, []))
        if f"feature:{f}" in (req.get("must") or []):
            if not present:
                m.diffs.append(f"no {f} on file")
        else:
            (m.has_nice if present else m.missing_nice).append(f)
    m.score += len(m.has_nice) * 0.3
    if m.diffs:
        m.level = "close"
    return m


def rank(listings: list[dict], req: dict, inv: Inv, rejected: set) -> list[Match]:
    out = [evaluate(l, req, inv) for l in listings if l.get("id") not in rejected]
    out = [m for m in out if m.level != "none"]
    out.sort(key=lambda m: (0 if m.level == "exact" else 1, len(m.diffs), -m.score, -(datetime.fromisoformat(m.listing["updated_at"]).timestamp() if m.listing.get("updated_at") else 0)))
    return out


# ── rendering (code, never the model) ──────────────────────────────────────────
def price_text(l: dict, currency: str) -> str:
    if l.get("price_minor") is None:
        return "Price on request"
    per = {"year": "/year", "month": "/month", "week": "/week", "night": "/night"}.get(l.get("price_period") or "", "")
    return fmt_money(l["price_minor"], l.get("currency") or currency) + per


def public_facts(l: dict, inv: Inv) -> list[str]:
    """Every customer-safe fact on the record, as "Label: value" strings. Staff-only attributes and internal notes are never included."""
    attrs, out = l.get("attributes") or {}, []
    for a in inv.public_attrs():
        v = attrs.get(a["name"])
        if v not in (None, "", []) and _norm(v) not in {"-", "n/a"}:
            out.append(f"{a.get('label') or a['name']}: {v}")
    if l.get("features"):
        out.append("Features: " + ", ".join(l["features"]))
    return out


def card_text(l: dict, inv: Inv, match: Optional[Match] = None) -> str:
    head = f"*{l['title']}*"
    where = ", ".join(x for x in (l.get("location"), l.get("city")) if x)
    lines = [head]
    kind = " · ".join(x for x in ((l.get("item_type") or "").title(), {"rent": "For rent", "sale": "For sale", "shortlet": "Shortlet"}.get(l.get("category") or "", (l.get("category") or "").title())) if x)
    if kind:
        lines.append(kind)
    if where:
        lines.append(f"📍 {where}")
    lines.append(f"💰 {price_text(l, inv.currency)}")
    lines += public_facts(l, inv)
    if (l.get("description") or "").strip():
        lines.append(l["description"].strip()[:500])
    if l.get("url"):
        lines.append(f"🔗 {l['url']}")
    if l.get("ref"):
        lines.append(f"Ref: {l['ref']}")
    if match and match.level == "close" and match.diffs:
        lines.append("Note: not an exact match — " + "; ".join(match.diffs) + ".")
    return "\n".join(lines)


def context_line(ref: str, m: Match, inv: Inv) -> str:
    l = m.listing
    where = ", ".join(x for x in (l.get("location"), l.get("city")) if x)
    facts = "; ".join(public_facts(l, inv))
    desc = (l.get("description") or "").strip().replace("\n", " ")[:220]
    kind = " ".join(x for x in (l.get("item_type"), f"for {l['category']}" if l.get("category") else None) if x)
    media = len(l.get("media") or [])
    verdict = ("EXACT MATCH for every must-have" if m.level == "exact" else "CLOSE, NOT EXACT — " + "; ".join(m.diffs))
    extra = (f" Nice-to-haves it has: {', '.join(m.has_nice)}." if m.has_nice else "") + (f" Nice-to-haves NOT on file: {', '.join(m.missing_nice)}." if m.missing_nice else "")
    return (f"[{ref}] {l['title']} — {kind or inv.noun}, {where or 'area not stated'} — {price_text(l, inv.currency)}. {verdict}.{extra}"
            f" Facts: {facts or 'none beyond the above'}. {desc} [{media} photo/video file(s) on file]")


# ── the capability ─────────────────────────────────────────────────────────────
_VOCAB: dict[str, tuple[float, set]] = {}
VOCAB_TTL = 120.0


def forget_vocab(tenant_id: str) -> None:
    _VOCAB.pop(tenant_id, None)


class _Share(BaseModel):
    ref: str


class _Ref(BaseModel):
    ref: str


class _Req(BaseModel):
    category: Optional[str] = None
    item_types: Optional[list[str]] = None
    locations: Optional[list[str]] = None
    max_budget: Optional[str] = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    must_have_features: list[str] = Field(default_factory=list)
    nice_to_have_features: list[str] = Field(default_factory=list)
    clear: list[str] = Field(default_factory=list)


@register
class ListingsCapability(Capability):
    name = "listings"

    @property
    def inv(self) -> Inv:
        return Inv.from_config(self.config, getattr(self.ctx.config, "currency", "NGN"))

    # memory on the contact
    def _mem(self, turn) -> dict:
        a = turn.contact.get("attributes") or {}
        return {"req": {**empty_req(), **(a.get("listing_req") or {})}, "mem": {"shown": [], "focus": None, "rejected": [], "snap": {}, **(a.get("listing_mem") or {})}}

    async def _vocab(self, turn) -> set:
        hit = _VOCAB.get(turn.tenant_id)
        if hit and time.monotonic() - hit[0] < VOCAB_TTL:
            return hit[1]
        words: set = set()
        for k, vs in self.inv.nearby.items():
            words.add(k); words.update(vs)
        start = 0
        while start < 20_000:                                   # paged: a PostgREST page is capped at 1,000 rows
            rows = (await turn.db.table("listings").select("location, city").neq("status", "archived").range(start, start + 999).execute()).data or []
            for r in rows:
                for f in ("location", "city"):
                    v = _norm(r.get(f))
                    if v and len(v) >= 3:
                        words.add(v)
                        for part in re.split(r"\s*[,/]\s*", v):
                            if len(part) >= 3:
                                words.add(part)
            if len(rows) < 1000:
                break
            start += 1000
        _VOCAB[turn.tenant_id] = (time.monotonic(), words)
        return words

    async def _by_ids(self, turn, ids: list[str]) -> dict[str, dict]:
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return {}
        rows = (await turn.db.table("listings").select("*").in_("id", ids).execute()).data or []
        return {r["id"]: r for r in rows}

    async def _candidates(self, turn, req: dict) -> list[dict]:
        inv = self.inv
        q = turn.db.table("listings").select("*").eq("status", "available")
        if req.get("category"):
            q = q.eq("category", req["category"])
        if req.get("max_price_minor"):
            q = q.lte("price_minor", int(req["max_price_minor"] * (1 + inv.price_tolerance)))
        return (await q.order("updated_at", desc=True).limit(int(self.config.get("max_candidates", 1000))).execute()).data or []

    def _sync_from_slots(self, turn, req: dict, mem: dict) -> None:
        """A budget / area / purpose the model recorded with record_slots (and the parser missed) still reaches the requirements."""
        specs = ((turn.config.capabilities.get("qualification") or {}).get("slots") or [])
        slots = ((turn.contact.get("attributes") or {}).get("slots") or {})
        snap = mem.get("snap") or {}
        inv = self.inv
        for s in specs:
            name, v = s.get("name"), slots.get(s.get("name"))
            if v in (None, "") or snap.get(name) == v:
                continue
            snap[name] = v
            if _norm(v) in ANY_WORDS:
                continue
            if s.get("type") == "money":
                amt = normalize_money(v)
                if amt:
                    req["max_price_minor"] = int(amt) * 100
            elif any(k in (name or "").lower() for k in ("location", "area", "city", "neighbourhood", "neighborhood")):
                vocab = _VOCAB.get(turn.tenant_id, (0, set()))[1]
                hits = [l for l in vocab if _has_word(_norm(v), l)] or [_norm(v)]
                req["locations"] = list(dict.fromkeys(hits))
            else:
                c = inv.canon(inv.categories, v) or next((k for k, ws in inv.categories.items() if _norm(v) in {_norm(w) for w in ws}), None)
                if c:
                    req["category"] = c
        mem["snap"] = snap

    async def _sync_to_slots(self, turn, req: dict, mem: dict) -> None:
        """...and what the parser understood is written to the qualification slots, so the assistant is never told to ask it again."""
        specs = ((turn.config.capabilities.get("qualification") or {}).get("slots") or [])
        known = ((turn.contact.get("attributes") or {}).get("slots") or {})
        new: dict = {}
        for s in specs:
            name = s.get("name") or ""
            if s.get("type") == "money" and req.get("max_price_minor"):
                v = req["max_price_minor"] // 100
            elif any(k in name.lower() for k in ("location", "area", "city", "neighbourhood", "neighborhood")) and req.get("locations"):
                v = ", ".join(x.title() for x in req["locations"])
            elif s.get("type") == "enum" and req.get("category"):
                words = {_norm(w) for w in [req["category"], *self.inv.categories.get(req["category"], [])]}
                v = next((val for val in s.get("values") or [] if _norm(val) in words or any(_norm(a) in words for a in (s.get("aliases") or {}).get(val, []))), None)
                if v is None:
                    continue
            else:
                continue
            if known.get(name) != v:
                new[name] = v
        if new:
            mem.setdefault("snap", {}).update(new)
            await turn.store.merge_slots(turn.contact, new)

    async def context(self, turn) -> str:
        inv = self.inv
        state = self._mem(turn)
        req, mem = state["req"], state["mem"]
        try:
            vocab = await self._vocab(turn)
            self._sync_from_slots(turn, req, mem)
            p = parse_message(turn.text, inv, vocab, req)
            shown_rows = await self._by_ids(turn, [*mem.get("shown", []), mem.get("focus")])
            shown = [shown_rows[i] for i in mem.get("shown", []) if i in shown_rows]
            # resolve "the second one" / "that one"
            target = None
            if p.ordinal is not None and shown:
                idx = len(shown) - 1 if p.ordinal == -1 else p.ordinal - 1
                target = shown[idx] if 0 <= idx < len(shown) else None
            elif mem.get("focus") in shown_rows:
                target = shown_rows[mem["focus"]]
            elif len(shown) == 1:
                target = shown[0]
            if p.reject and target:
                mem["rejected"] = list(dict.fromkeys([*mem.get("rejected", []), target["id"]]))
                if mem.get("focus") == target["id"]:
                    mem["focus"] = None
                target = None
            elif target and (p.ordinal is not None or p.about_focus):
                mem["focus"] = target["id"]
            focus = shown_rows.get(mem.get("focus")) if mem.get("focus") else None
            # relative changes need a reference point: the property under discussion, else the current requirement
            if p.bigger:
                num = next((a for a in inv.attributes if a.get("type") == "number" and a.get("match") == "min" and a.get("words")), None)
                if num:
                    base = _num(((focus or {}).get("attributes") or {}).get(num["name"])) or float((req.get("attrs") or {}).get(num["name"], {}).get("value") or 0)
                    if base:
                        req.setdefault("attrs", {})[num["name"]] = {"value": base + 1}; p.changed.append(f"{num['name']}={base + 1:g}")
            if p.cheaper:
                ref_price = (focus or {}).get("price_minor") or req.get("max_price_minor")
                if ref_price:
                    req["max_price_minor"] = int(ref_price * 0.9); p.changed.append("budget lowered")
            await self._sync_to_slots(turn, req, mem)
            matches = rank(await self._candidates(turn, req), req, inv, set(mem.get("rejected") or [])) if has_criteria(req) else []
        except Exception as e:
            await turn.events.warn("LISTINGS_LOOKUP_FAILED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, error=str(e)[:200])
            return (f"{inv.noun.upper()} SEARCH: unavailable right now — do not describe, price or promise any {inv.noun}; "
                    "say you'll check and get back to them, or offer to have a person follow up.")
        turn.scratch["listing_state"] = {"req": req, "mem": mem, "changed": p.changed}
        exact = [m for m in matches if m.level == "exact"]
        close = [m for m in matches if m.level == "close"]
        top = (exact[:4] + close[: max(2, 5 - len(exact[:4]))])[:5]
        refs: dict[str, dict] = {}
        verdicts: dict[str, Match] = {}
        lines = [f"{inv.noun.upper()} SEARCH (from the agency's live inventory; ONLY these records exist for you — never describe, price or promise anything else):"]
        lines.append("CUSTOMER WANTS: " + (describe_req(req, inv) or "nothing specific yet — find out what they need (one question at a time)."))
        if p.changed:
            lines.append("Updated from their latest message: " + ", ".join(p.changed) + ".")
        n = 0
        def add(m: Match) -> str:
            nonlocal n
            for r, l in refs.items():
                if l["id"] == m.listing["id"]:
                    return r
            n += 1
            r = f"L{n}"
            refs[r], verdicts[r] = m.listing, m
            return r
        if has_criteria(req):
            if top:
                lines.append(f"MATCHES ({len(exact)} exact, {len(close)} close):")
                for m in top:
                    lines.append(context_line(add(m), m, inv))
            else:
                lines.append(f"MATCHES: none. No available {inv.noun} meets these requirements. Say so plainly. Offer to widen ONE thing "
                             "(nearby area, budget, type, size) and ask which they'd accept — do not invent options.")
        if shown:
            lines.append("LAST OPTIONS SHOWN TO THE CUSTOMER, in order (\"the first one\" = 1):")
            for i, l in enumerate(shown, 1):
                m = evaluate(l, req, inv) if l.get("status") == "available" else Match(l, "none")
                r = add(m)
                status = "" if l.get("status") == "available" else f" — NO LONGER AVAILABLE ({l.get('status')}): tell them, don't offer it"
                lines.append(f"  {i}) [{r}] {l['title']} — {price_text(l, inv.currency)}{status}" + (" [REJECTED by the customer]" if l["id"] in (mem.get("rejected") or []) else ""))
        if focus:
            m = evaluate(focus, req, inv) if focus.get("status") == "available" else Match(focus, "none")
            r = add(m)
            lines.append(f"BEING DISCUSSED NOW: [{r}] {focus['title']} — {price_text(focus, inv.currency)}. "
                         + ("" if focus.get("status") == "available" else f"It is NO LONGER AVAILABLE ({focus.get('status')}) — say so and offer the closest alternatives. "))
            lines.append("  On file: " + ("; ".join(public_facts(focus, inv)) or "no extra details") + ". " + (focus.get("description") or "")[:400].replace("\n", " "))
            for name in p.asked_attrs:
                a = inv.attr(name)
                val = ((focus.get("attributes") or {}).get(name)) if a else None
                if a and val not in (None, ""):
                    lines.append(f"  They asked about {a.get('label') or name}: on file = {val}.")
                elif name in inv.features:
                    on = name in {_norm(f) for f in focus.get("features") or []}
                    lines.append(f"  They asked about {name}: " + ("listed as a feature." if on else "NOT on file — say you'll confirm with the team; never guess."))
                else:
                    lines.append(f"  They asked about {(a or {}).get('label') or name}: NOT on file — say you'll confirm with the team; never guess.")
        lines.append("RULES: Present EXACT matches as matches. A CLOSE one is never 'a match' or 'perfect': name exactly how it differs and ask if they'd "
                     "consider it. To show photos/details propose share_listing with its ref. When they change what they want, propose update_requirements. "
                     "When they turn one down, propose reject_listing. When you list options, write each title exactly as shown. Book a viewing only for an available record.")
        turn.scratch["listing_refs"] = refs
        turn.scratch["listing_verdicts"] = verdicts
        turn.scratch["listing_focus"] = focus
        turn.scratch["listing_has_exact"] = bool(exact)
        turn.scratch["listing_has_close"] = bool(close)
        return "\n".join(lines)

    def tools(self) -> list[Tool]:
        inv_noun = self.config.get("noun") or "listing"

        async def share_listing(turn, args: _Share) -> ToolResult:
            ref = args.ref.strip().upper()
            l = (turn.scratch.get("listing_refs") or {}).get(ref)
            if not l:
                return ToolResult(ok=False, internal_error=f"unknown ref {args.ref}")
            fresh = (await self._by_ids(turn, [l["id"]])).get(l["id"])          # re-read: it may have been reserved a second ago
            if not fresh or fresh.get("status") != "available":
                return ToolResult(ok=False, message=f"Sorry — *{l['title']}* has just come off the market ({(fresh or {}).get('status', 'unavailable')}). "
                                                    f"Would you like me to show you the closest alternatives?")
            inv = self.inv
            st = turn.scratch.get("listing_state") or self._mem(turn)
            m = evaluate(fresh, st["req"], inv)
            await turn.out.text(card_text(fresh, inv, m), meta={"kind": "listing_card", "listing_id": fresh["id"]}, typing=False)
            for med in (fresh.get("media") or [])[: int(self.config.get("max_media", 4))]:
                if isinstance(med, dict) and med.get("url"):
                    await turn.out.media(med["url"], med.get("type", "image"))
            await turn.events.info("LISTING_SHARED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="listing", ref_id=fresh["id"], level=m.level)
            turn.scratch.setdefault("listings_shared", []).append(fresh["id"])
            return ToolResult(data={"listing_id": fresh["id"], "title": fresh["title"], "level": m.level})

        async def reject_listing(turn, args: _Ref) -> ToolResult:
            l = (turn.scratch.get("listing_refs") or {}).get(args.ref.strip().upper())
            if not l:
                return ToolResult(ok=False, internal_error=f"unknown ref {args.ref}")
            st = turn.scratch.setdefault("listing_state", self._mem(turn))
            st["mem"]["rejected"] = list(dict.fromkeys([*st["mem"].get("rejected", []), l["id"]]))
            if st["mem"].get("focus") == l["id"]:
                st["mem"]["focus"] = None
            return ToolResult(data={"listing_id": l["id"]})

        async def update_requirements(turn, args: _Req) -> ToolResult:
            inv = self.inv
            st = turn.scratch.setdefault("listing_state", self._mem(turn))
            req, changed, rejected = st["req"], [], []
            for k in args.clear:
                if k in ("category", "max_budget", "budget"):
                    req["category" if k == "category" else "max_price_minor"] = None; changed.append(f"cleared {k}")
                elif k in ("item_types", "locations", "features"):
                    req[k] = []; changed.append(f"cleared {k}")
                elif k in (req.get("attrs") or {}):
                    req["attrs"].pop(k); changed.append(f"cleared {k}")
            if args.category:
                c = inv.canon(inv.categories, args.category)
                (req.__setitem__("category", c), changed.append(f"category={c}")) if c else rejected.append("category")
            if args.item_types is not None:
                ts = [t for t in (inv.canon(inv.item_types, x) for x in args.item_types) if t]
                req["item_types"] = ts; changed.append("type=" + "/".join(ts) if ts else "any type")
            if args.locations is not None:
                locs = [_norm(x) for x in args.locations if _norm(x) and _norm(x) not in ANY_WORDS]
                req["locations"] = locs; changed.append("area=" + ("/".join(locs) or "any"))
            if args.max_budget:
                amt = normalize_money(args.max_budget)
                (req.__setitem__("max_price_minor", int(amt) * 100), changed.append(f"budget={amt}")) if amt else rejected.append("max_budget")
            for name, v in args.attributes.items():
                a = inv.attr(name)
                if not a or not a.get("public", True):
                    rejected.append(name); continue
                if a.get("type") == "number":
                    n = _num(v)
                    if n is None:
                        rejected.append(name); continue
                    req.setdefault("attrs", {})[name] = {"value": n}
                elif a.get("type") == "enum":
                    c = next((x for x in a.get("values") or [] if _norm(x) == _norm(v)), None) or inv.canon(a.get("aliases") or {}, str(v))
                    if not c:
                        rejected.append(name); continue
                    req.setdefault("attrs", {})[name] = {"value": c}
                else:
                    req.setdefault("attrs", {})[name] = {"value": True if _norm(v) in {"yes", "true", "needed", "required"} or v is True else str(v)[:80]}
                changed.append(name)
            for f, must in [*((x, True) for x in args.must_have_features), *((x, False) for x in args.nice_to_have_features)]:
                c = inv.canon(inv.features, f)
                if not c:
                    rejected.append(f); continue
                req["features"] = list(dict.fromkeys([*(req.get("features") or []), c]))
                tag = f"feature:{c}"
                req["must"] = sorted(set(req.get("must") or []) | {tag}) if must else [x for x in req.get("must") or [] if x != tag]
                changed.append(c)
            await self._sync_to_slots(turn, req, st["mem"])
            return ToolResult(data={"changed": changed, "rejected": rejected, "now": describe_req(req, inv)})

        return [
            Tool("share_listing", f"send the full card + photos of ONE {inv_noun} from the {inv_noun.upper()} SEARCH block (by its ref, e.g. L2) when the customer "
                 "asks to see it, asks for its photos/details/link, or agrees to see it", _Share, share_listing, self.name),
            Tool("update_requirements", f"record a change to what the customer wants in a {inv_noun} that the CUSTOMER WANTS line doesn't show yet "
                 "(category, item_types, locations, max_budget, attributes like {\"bedrooms\": 3}, must_have_features, nice_to_have_features, clear=[...])",
                 _Req, update_requirements, self.name),
            Tool("reject_listing", f"the customer said no to one {inv_noun} (by ref): it won't be offered again", _Ref, reject_listing, self.name),
        ]

    def check_reply(self, turn, reply: str, results: list) -> Optional[str]:
        """A CLOSE alternative must never be called a match. If the model does it with no exact match on the table, drop that sentence."""
        if turn.scratch.get("listing_has_exact") or not turn.scratch.get("listing_has_close"):
            return None
        pats = [r"\b(perfect|exact|ideal|great)\s+(match|fit)\b", r"\bexactly what you('| a)re\b", r"\b(meets|ticks|checks) (all|every)\b",
                r"\ball (of )?your (requirements|criteria|boxes)\b"]
        if any(re.search(p, reply, re.I) for p in pats):
            cleaned = guards.strip_sentences(reply, pats)
            return cleaned if guards.has_words(cleaned) else "I don't have an exact match for everything you asked for, but I have close options — want me to show you how they differ?"
        return None

    async def after_turn(self, turn) -> None:
        st = turn.scratch.get("listing_state")
        if not st:
            return
        req, mem = st["req"], st["mem"]
        refs: dict = turn.scratch.get("listing_refs") or {}
        shared = turn.scratch.get("listings_shared") or []
        reply = _norm(turn.scratch.get("reply_text") or "")
        # The options the customer now has in front of them, in the order they saw them: cards sent this turn, then records named in the reply.
        named = sorted(((reply.find(_norm(l["title"])), l["id"]) for l in refs.values() if _norm(l["title"]) and _norm(l["title"]) in reply), key=lambda x: x[0])
        order = list(dict.fromkeys([*shared, *(i for _, i in named)]))
        if order:
            mem["shown"] = order[:6]
            if shared:
                mem["focus"] = shared[-1]
            elif len(order) == 1:
                mem["focus"] = order[0]
            elif mem.get("focus") not in order:
                mem["focus"] = None
        attrs = dict(turn.contact.get("attributes") or {})
        if attrs.get("listing_req") == req and attrs.get("listing_mem") == mem:
            return
        attrs["listing_req"], attrs["listing_mem"] = req, mem
        turn.contact["attributes"] = attrs
        try:
            await turn.store.set_contact(turn.contact["id"], attributes=attrs)
        except Exception as e:
            await turn.events.warn("LISTING_MEMORY_SAVE_FAILED", tenant_id=turn.tenant_id, error=str(e)[:160])
