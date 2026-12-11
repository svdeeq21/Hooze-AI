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
from functools import lru_cache
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

from hooze.capabilities import consult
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
# "do you have a flat in Jabi?", "is there any land in Kuje?", "una get duplex for Lugbe?": a question that IS the search (unlike "is it a duplex?")
SEARCH_Q = re.compile(r"\b(do you have|do you get|have you got|got any|is there|are there|any|anything|what about|how about|do you sell|una get|you get|"
                      r"available|looking for|i need|i want)\b", re.I)
# an area they name that the agency has no record of: "for Idu", "in Dei-Dei". Capitalised words only (lowercase is too often not a place).
PLACE_PHRASE = re.compile(r"\b(?:in|at|around|near|for|inside|within|close to|off)\s+((?:[A-Z][\w'’-]+)(?:[ -](?:[A-Z][\w'’-]+|\d{1,2}))?)")
NOT_PLACES = {"me", "my", "us", "our", "you", "your", "him", "her", "them", "mum", "mom", "dad", "wife", "husband", "family", "kids", "children",
              "sale", "rent", "cash", "naira", "now", "today", "tomorrow", "weekend", "morning", "afternoon", "evening", "night", "sir", "ma", "madam",
              "god", "jesus", "allah", "nigeria", "fct", "naija", "the", "a", "an", "this", "that", "good", "nice", "total", "advance", "instalments",
              "installments", "person", "dollars", "usd", "christmas", "easter", "sallah", "ramadan", "january", "february", "march", "april", "may",
              "june", "july", "august", "september", "october", "november", "december", "monday", "tuesday", "wednesday", "thursday", "friday",
              "saturday", "sunday", "i", "it", "real", "estate", "investment", "office", "business", "work", "school", "church", "mosque", "year", "month"}
# Typed in lowercase ("in mpape, not more than 50m"), one word only, and only where the message is a search and the word ends the phrase
# (a comma, the end, or "for / under / not more than..."). Never after "for" ("for sale"), and never a word on this list or one ending in -ing.
LOWER_PLACE = re.compile(r"\b(?:in|at|around|near|inside|within|off)\s+([a-z][a-z'’]{2,}(?:-[a-z]{2,})?)"
                         r"(?=\s*(?:[,.;!?)]|$)|\s+(?:for|under|below|not|within|budget|between|from|max|maximum|less|no|area|axis|district|side|pls|please|abeg|o)\b)")
LOWER_NOT_PLACES = {"full", "time", "mind", "view", "place", "case", "fact", "general", "particular", "town", "city", "there", "here", "which", "any", "all",
                    "once", "least", "last", "first", "home", "need", "progress", "stock", "budget", "range", "hand", "bulk", "addition", "detail", "details",
                    "pictures", "picture", "photos", "photo", "videos", "video", "english", "hausa", "yoruba", "igbo", "pidgin", "charge", "touch", "kind",
                    "love", "future", "question", "mine", "ours", "yours", "one", "two", "three", "four", "five", "weeks", "days", "months", "years",
                    "property", "properties", "market", "road", "airport", "junction", "hospital", "university", "centre", "center", "express", "expressway",
                    "area", "village", "street", "close", "location", "neighbourhood", "neighborhood", "whatsapp", "chat", "line", "private", "public", "dm",
                    "inbox", "kobo", "dollar", "pounds", "transfer", "bank", "card", "installment", "instalment"}           # on top of NOT_PLACES
REF_Q = re.compile(r"\b(does|is|has|was) (it|that|this|the \w+ one)\b|\b(that|this) one\b", re.I)
FOCUS_WORDS = re.compile(r"\b(it|that|this|that one|this one|that property|this property|that house|that flat|that place|the property|the house|the flat)\b", re.I)


def _norm(s: Any) -> str:
    return " ".join(str(s or "").split()).lower()


@lru_cache(maxsize=8192)
def _word_re(phrase: str) -> "re.Pattern":
    return re.compile(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])")


def _has_word(text: str, phrase: str) -> bool:
    """Whole-word / whole-phrase match. NEVER a substring test ("port" must not match "airport")."""
    return bool(phrase) and _word_re(phrase.lower()).search(text) is not None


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
    family_of: dict = field(default_factory=dict)      # item type -> family (Inventory.type_families): another family is never "close"
    around: dict = field(default_factory=dict)         # area -> areas next to it, BOTH directions of `nearby` (for the general picture only)

    @classmethod
    def from_config(cls, c: dict, currency: str) -> "Inv":
        from hooze.config_engine.presets import default_type_families
        near = {_norm(k): [_norm(x) for x in v] for k, v in (c.get("nearby") or {}).items()}
        around: dict[str, list[str]] = {}
        for k, vs in near.items():
            for v in vs:
                around.setdefault(k, []).append(v)
                around.setdefault(v, []).append(k)
        fams = c.get("type_families") or default_type_families(c.get("item_types"))
        return cls(noun=c.get("noun") or "listing", categories=c.get("categories") or {}, item_types=c.get("item_types") or {},
                   attributes=c.get("attributes") or [], features=c.get("features") or {}, nearby=near,
                   price_tolerance=float(c.get("price_tolerance", 0.15)), currency=currency,
                   family_of={t: f for f, ts in fams.items() for t in ts}, around={k: list(dict.fromkeys(v)) for k, v in around.items()})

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


# Speed (measured with scripts/simulate_leads.py): every message compares each candidate's title with every type word, several times
# (matching, the general picture, variety). Compiling those patterns once per vocabulary, and reading each title's types once, is what
# keeps a search over hundreds of records in milliseconds. Both caches are keyed by the vocabulary's CONTENT, so an edited one is new.
_PATTERNS: dict[tuple, tuple] = {}
_TITLE_TYPES: dict[tuple, list] = {}


def _table_sig(table: dict) -> tuple:
    return tuple((k, tuple(ws)) for k, ws in table.items())


def _patterns(table: dict) -> tuple[tuple, list]:
    sig = _table_sig(table)
    hit = _PATTERNS.get(sig)
    if hit is None:
        pairs = sorted(((w, k) for k, ws in table.items() for w in [k, *ws]), key=lambda p: -len(p[0]))
        if len(_PATTERNS) > 256:
            _PATTERNS.clear()
        hit = _PATTERNS[sig] = (sig, [(_word_re(_norm(w)), k) for w, k in pairs if _norm(w)])
    return hit


def _term_spans(t: str, table: dict) -> list[tuple[int, int, str]]:
    """(start, end, canonical key) of every term of `table` in the NORMALISED text t, longest phrase first, never overlapping."""
    spans: list[tuple[int, int, str]] = []
    for rx, k in _patterns(table)[1]:
        for m in rx.finditer(t):
            if any(a < m.end() and m.start() < b for a, b, _ in spans):
                continue
            spans.append((m.start(), m.end(), k))
    return spans


def find_terms(text: str, table: dict) -> list[str]:
    """Canonical keys of `table` whose words occur in text, longest phrase first (so "semi detached" wins over "detached")."""
    return list(dict.fromkeys(k for _, _, k in _term_spans(_norm(text), table)))


# ── item types: "semi-detached duplex" is ONE type made of two words, "a flat or a duplex" is two alternatives ─────────────────
def _type_groups_at(t: str, inv: Inv) -> list[tuple[int, list[str]]]:
    """(start, group) for the NORMALISED text t. See type_groups_in."""
    out: list[tuple[int, list[str]]] = []
    prev_end = None
    for s, e, k in sorted(_term_spans(t, inv.item_types)):
        if out and prev_end is not None and re.fullmatch(r"[\s-]*", t[prev_end:s]):
            if k not in out[-1][1]:
                out[-1][1].append(k)
        else:
            out.append((s, [k]))
        prev_end = e
    return out


def type_groups_in(text: str, inv: Inv) -> list[list[str]]:
    """Type words written next to each other describe ONE thing and must ALL hold ("semi-detached duplex" -> [["semi-detached",
    "duplex"]]); type words apart are alternatives ("a flat or a duplex" -> [["flat"], ["duplex"]])."""
    return _dedupe_groups([g for _, g in _type_groups_at(_norm(text), inv)])


# "no duplex", "not a bungalow", "anything but a terrace", "I don't want a flat", "forget the duplex": said right before the type
NEG_BEFORE = re.compile(r"(?:\bno|\bnot|\bnot interested in|\bwithout|\bexcept|\bother than|\banything but|\bdon'?t (?:want|like|need)|\bforget(?: about)?|\bexclude|"
                        r"\bskip|\bdrop|\bno more)\s+(?:(?:an?|the|any)\s+)?(?:[a-z0-9-]+\s+)?$")


def _dedupe_groups(groups) -> list[list[str]]:
    out: list[list[str]] = []
    for g in groups or []:
        g = list(dict.fromkeys(x for x in g if x))
        if g and not any(set(g) == set(o) for o in out):
            out.append(g)
    return out


def _flat(groups: list[list[str]]) -> list[str]:
    return list(dict.fromkeys(x for g in groups for x in g))


def req_groups(req: dict, key: str = "item_types", gkey: str = "type_groups") -> list[list[str]]:
    """The wanted (or excluded) type groups. A requirement saved before groups existed, or edited elsewhere, counts each type alone."""
    flat = list(req.get(key) or [])
    groups = _dedupe_groups(req.get(gkey))
    if groups and set(_flat(groups)) == set(flat):
        return groups
    return [[x] for x in flat]


def types_phrase(groups: list[list[str]]) -> str:
    return " or ".join(" ".join(g) for g in groups)


def set_wanted_types(req: dict, groups: list[list[str]]) -> None:
    groups = _dedupe_groups(groups)
    req["type_groups"], req["item_types"] = groups, _flat(groups)
    # asking for a type again lifts an earlier "no duplex"; "no semi-detached" stays when they now ask for "a duplex"
    ex = [e for e in req_groups(req, "excluded_types", "excluded_groups") if not any(set(e) <= set(g) for g in groups)]
    req["excluded_groups"], req["excluded_types"] = ex, sorted(_flat(ex))


def listing_types(l: dict, inv: Inv) -> list[str]:
    """What the record says it is: its type field plus type words in its title ("4-Bed Semi-Detached Duplex" -> semi-detached, duplex),
    and the full type a website sent ("semi-detached duplex", kept as attributes.type_detail by the website feed)."""
    detail = (l.get("attributes") or {}).get("type_detail")
    text = " ".join(x for x in (l.get("title"), detail) if isinstance(x, str))
    it = l.get("item_type")
    key = (_patterns(inv.item_types)[0], text, it)
    found = _TITLE_TYPES.get(key)
    if found is None:
        found = list(dict.fromkeys(k for _, _, k in sorted(_term_spans(_norm(text), inv.item_types))))
        if it and it not in found:
            found.insert(0, it)
        if len(_TITLE_TYPES) > 50_000:
            _TITLE_TYPES.clear()
        _TITLE_TYPES[key] = found
    return list(found)


# ── requirements ───────────────────────────────────────────────────────────────
def empty_req() -> dict:
    return {"category": None, "item_types": [], "type_groups": [], "locations": [], "max_price_minor": None, "attrs": {}, "features": [], "must": [],
            "excluded_types": [], "excluded_groups": []}


def describe_req(req: dict, inv: Inv) -> str:
    bits = []
    if req.get("category"):
        bits.append(req["category"])
    if req.get("item_types"):
        bits.append(types_phrase(req_groups(req)))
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
    pick: Optional[str] = None                        # "the Sangotedo one" -> the id of the ONE shown option it describes
    ambiguous: list = field(default_factory=list)     # ...or the ids of the shown options it could mean (ask which)
    ref_words: str = ""                               # the words they used for it
    unknown_place: str = ""                           # an area they named that no listing (and no nearby map) mentions: "Idu"


# "the Sangotedo one", "the Ikate flat", "the semi-detached duplex", "the one in Ajah", "the one with the pool"
_REF_WORD = r"(?!(?:the|a|an|that|this|and|or|but|is|are|was|were|not|than|then|if|so)\b)[a-z0-9][a-z0-9'/-]*"
_REF_GENERIC = r"one|option|listing|property|house|home|place|unit"
_REF_PREP = r"in|at|on|around|near|from|with|along|by|off"
_REF_SKIP = {"one", "option", "listing", "property", "house", "home", "place", "unit", "in", "at", "on", "around", "near", "from", "with",
             "along", "by", "off", "me", "you", "please", "pls", "plz", "other", "again", "there", "here", "just", "really", "very"}


def _record_text(l: dict) -> str:
    return _norm(" ".join(str(x) for x in (l.get("title"), l.get("location"), l.get("city"), l.get("ref"), *(l.get("features") or [])) if x))


def refer_to_shown(t: str, inv: Inv, shown: list[dict], vocab: set) -> tuple[Optional[tuple[int, int]], list[dict], str, bool]:
    """Does the (normalised) message describe ONE of the options the customer was shown, by its area, type, street or a feature?
    Returns (span of the words used, the options it fits, the words, named by more than its type). Every word that means something
    (a known area, a type, a word on one of the shown records) must hold for the option; filler ("nice", "big") is ignored.
    No fit -> (None, [], "", False)."""
    if not shown:
        return None, [], "", False
    tw = {_norm(w) for k, ws in inv.item_types.items() for w in [k, *ws]}
    type_words = "|".join(re.escape(w) for w in sorted(tw, key=len, reverse=True))
    nouns = _REF_GENERIC + ("|" + type_words if type_words else "")
    singular = tw | set(_REF_GENERIC.split("|"))
    shapes = [r"\b(?:the|that|this)\s+(?:" + _REF_GENERIC + r")\s+(?:" + _REF_PREP + r")\s+(?:the\s+)?((?:" + _REF_WORD + r"\s*){1,4})",
              r"\b(?:the|that|this)\s+((?:" + _REF_WORD + r"\s+){0,4}(?:" + nouns + r"))(?![a-z0-9])"]
    texts = {l["id"]: _record_text(l) for l in shown}
    known_words = {w for txt in texts.values() for w in re.findall(r"[a-z0-9][a-z0-9'/-]*", txt)}
    known_words |= {w for v in vocab for w in _norm(v).split()}
    for shape in shapes:
        for m in re.finditer(shape, t):
            words = m.group(1).strip()
            last = words.split()[-1] if words else ""
            if last.endswith("s") and (last[:-1] in singular or last[:-2] in singular):
                continue                                         # "the flats", "the duplexes": several things, a search, not one option
            want_types = set(find_terms(words, inv.item_types))
            rest = words
            for s, e, _ in sorted(_term_spans(words, inv.item_types), reverse=True):
                rest = rest[:s] + " " + rest[e:]
            must = [w for w in rest.split() if w not in _REF_SKIP and (w in known_words or any(_has_word(x, w) for x in texts.values()))]
            if not want_types and not must:
                continue
            fits = [l for l in shown if want_types <= set(listing_types(l, inv)) and all(_has_word(texts[l["id"]], w) for w in must)]
            if len(fits) == 1 or (fits and must):            # a type alone that fits several is a new search, not a reference
                return (m.start(), m.end()), fits, words, bool(must)
    return None, [], "", False


def parse_message(text: str, inv: Inv, locations_vocab: set, req: dict, shown: Optional[list[dict]] = None) -> Parsed:
    """Update `req` IN PLACE from one customer message. Deterministic and conservative: it only acts on words it recognises.
    `shown` = the options the customer has in front of them, so "the Sangotedo one" picks one of them instead of becoming a new area."""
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
    # "the Sangotedo one": the words that name a shown option are NOT a new requirement, so they are taken out of what is parsed below
    tr, named = t, False
    if p.ordinal is None and not p.reset:
        span, fits, words, named = refer_to_shown(t, inv, list(shown or []), locations_vocab)
        if span:
            p.ref_words = words
            if len(fits) == 1:
                p.pick = fits[0]["id"]
            else:
                p.ambiguous = [l["id"] for l in fits]
            tr = t[:span[0]] + " " + t[span[1]:]
    if REJECT.search(t) and (p.ordinal is not None or p.pick or FOCUS_WORDS.search(t)):
        p.reject = True
    # "Is it close to Ikoyi?" / "does the second one have parking?" / "is the Ikate flat 3 bedrooms?" ask ABOUT a record; they don't change
    # what the customer wants. A record named only by its type ("do you have the 4 bed version of the flat?") still can.
    ref_q = is_q and (p.ordinal is not None or (named and (p.pick is not None or bool(p.ambiguous))) or REF_Q.search(t) is not None)
    search_q = is_q and not ref_q and SEARCH_Q.search(t) is not None and not FOCUS_WORDS.search(t)
    # category
    cats = find_terms(tr, inv.categories)
    if len(cats) == 1 and cats[0] != req.get("category") and not ref_q:
        req["category"] = cats[0]; p.changed.append(f"category={cats[0]}")
    # item types ("semi-detached duplex" must be BOTH; "flat or duplex" is either)
    at = _type_groups_at(tr, inv)
    groups = _dedupe_groups([g for _, g in at])
    if groups and not p.reject and not ref_q:
        neg = _dedupe_groups([g for s, g in at if NEG_BEFORE.search(tr[:s])])          # "no duplex please", "not a flat, a terrace"
        if not neg and REJECT.search(t) and p.ordinal is None and not p.reset:
            neg = groups                                                                  # "drop the duplex idea"
        pos = [g for g in groups if not any(set(g) == set(n) for n in neg)]
        if neg:
            ex = _dedupe_groups([*req_groups(req, "excluded_types", "excluded_groups"), *neg])
            req["excluded_groups"], req["excluded_types"] = ex, sorted(_flat(ex))
            keep = [g for g in req_groups(req) if not any(set(e) <= set(g) for e in neg)]
            req["type_groups"], req["item_types"] = keep, _flat(keep)
            p.changed.append("not " + "/".join(" ".join(g) for g in neg))
        if pos and (not is_q or search_q or re.search(r"\b(want|looking|need|prefer|interested|rather|instead|actually)\b", t)):
            if sorted(sorted(g) for g in pos) != sorted(sorted(g) for g in req_groups(req)):
                set_wanted_types(req, pos); p.changed.append("type=" + "/".join(" ".join(g) for g in pos))
    # numeric attributes: "3 bed", "three-bedroom", "4br"
    for a in inv.attributes:
        if a.get("type") != "number" or not a.get("words"):
            continue
        words = "|".join(re.escape(_norm(w)) for w in sorted(a["words"], key=len, reverse=True))
        mm = re.search(r"\b(\d{1,2}|" + "|".join(k for k in NUM_WORDS if k != "a") + r")\s*[- ]?\s*(?:" + words + r")\b", tr)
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
    locs = [l for l in sorted(locations_vocab, key=len, reverse=True) if _has_word(tr, l)]
    kept: list[str] = []
    for l in locs:                                            # "lekki phase 1" makes the bare "lekki" inside it redundant
        if not any(l != k and _has_word(k, l) for k in kept):
            kept.append(l)
    if not kept and not ref_q:
        searching = bool(groups or cats or MONEY_CUE.search(text or "") or SEARCH_Q.search(t) or re.search(r"\b(what|how) about\b", t))
        place = unknown_place(text, inv, locations_vocab, searching=searching)
        if place:                                             # nothing is listed there; matching other areas as EXACT would be untrue
            p.unknown_place = place
            kept = [_norm(place)]
    if kept and not p.reject and not ref_q:
        if any(w in tr for w in (" or ", " and ", "also", "as well")) and req.get("locations") and not re.search(r"\b(instead|rather|actually|what about|how about)\b", t):
            new = list(dict.fromkeys([*(req.get("locations") or []), *kept]))
        else:
            new = kept
        if new != req.get("locations"):
            req["locations"] = new; p.changed.append("area=" + "/".join(new))
    # features + attribute questions
    feats = find_terms(tr, inv.features)
    attr_hits = [a["name"] for a in inv.public_attrs() if a.get("type") != "number" and any(_has_word(tr, _norm(w)) for w in a.get("words") or [])]
    if is_q and not search_q:
        p.asked_attrs = list(dict.fromkeys(attr_hits + feats))
    elif feats and not p.reject:
        cur = list(req.get("features") or [])
        add = [f for f in feats if f not in cur]
        if add:
            req["features"] = cur + add; p.changed.append("features+=" + ",".join(add))
        if MUST.search(t):
            req["must"] = sorted(set((req.get("must") or []) + [f"feature:{f}" for f in feats]))
    if is_q and (FOCUS_WORDS.search(t) or p.ordinal is not None or p.pick or p.asked_attrs or re.search(r"\b(how much|price|cost|inspect|view|visit|see it)\b", t)):
        p.about_focus = True
    return p


def unknown_place(text: str, inv: Inv, vocab: set, *, searching: bool = False) -> str:
    """A place name after in/at/around/for... that is in no listing, no nearby map and none of the inventory's own words.
    Conservative on purpose: "for Idu" / "in Dei-Dei" yes; "for Sale", "in January", "for my Wife", no. Lowercase ("in mpape, under 50m") only
    when the message is a search (`searching`), as one word that closes the phrase, and never a word on LOWER_NOT_PLACES or ending in -ing."""
    known = {_norm(w) for table in (inv.categories, inv.item_types, inv.features) for k, ws in table.items() for w in (k, *ws)}
    known |= {_norm(w) for a in inv.attributes for w in (a.get("words") or [])}

    def unknown(phrase: str) -> bool:
        n = _norm(phrase)
        words = n.split()
        if not words or len(n) < 3 or len(n) > 30 or words[0] in NOT_PLACES or n in NOT_PLACES:
            return False
        if any(w in known or w in NOT_PLACES for w in words) or n in known:
            return False
        return not any(_has_word(n, v) or _has_word(v, n) for v in vocab)

    for m in PLACE_PHRASE.finditer(text or ""):
        phrase = m.group(1).strip(" -'’")
        if unknown(phrase):
            return phrase
    if searching:
        for m in LOWER_PLACE.finditer(text or ""):
            word = m.group(1).strip("'’")
            if word in LOWER_NOT_PLACES or word.endswith("ing") or not unknown(word):
                continue
            return "-".join(p.capitalize() for p in word.split("-"))          # "dei-dei" -> "Dei-Dei", as the agency would write it
    return ""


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


_NOT_IN = re.compile(r"\b(?:near|close to|next to|off|opposite|beside|behind|around|by|before|after|minutes? from|mins? from|from)\s*$")


def _title_places(l: dict, area: str) -> bool:
    """The title names the area ("4-Bed Semi-Detached Duplex, Sangotedo" is in Sangotedo even when the area field says Ajah), but
    not when the title only says it is NEAR it ("3 bed near Lekki", "off Admiralty Road")."""
    title = _norm(l.get("title"))
    for m in re.finditer(r"(?<![a-z0-9])" + re.escape(area) + r"(?![a-z0-9])", title):
        if not _NOT_IN.search(title[: m.start()]):
            return True
    return False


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
            # within budget: best near the top of it (a ₦45m home for a ₦50m budget beats a ₦10m one of another class), never zero
            m.score += 1 - abs(price / mx - 0.85) * 0.5
    # location
    locs = req.get("locations") or []
    if locs:
        lt = _loc_text(l)
        if any(_has_word(lt, x) or _title_places(l, x) for x in locs):
            m.score += 2
        else:
            near = next((x for x in locs for n in inv.nearby.get(x, []) if _has_word(lt, n)), None)
            if near:
                m.diffs.append(f"it's in {(l.get('location') or l.get('city') or '').strip()}, close to {near.title()} rather than in it")
            else:
                m.level = "none"; return m
    # type: every word of ONE wanted group must hold ("semi-detached duplex" is not met by a plain or a fully detached duplex)
    have_l = listing_types(l, inv)
    have = set(have_l)
    if have and any(set(e) <= have for e in req_groups(req, "excluded_types", "excluded_groups")):
        m.level = "none"; return m
    want = req_groups(req)
    if want and not any(set(g) <= have for g in want):
        if inv.family_of and have:                             # a house is not a near miss for a plot of land, nor a shop for a home
            wf = {inv.family_of[t] for g in want for t in g if t in inv.family_of}
            hf = {inv.family_of[t] for t in have if t in inv.family_of}
            if wf and hf and not (wf & hf):
                m.level = "none"; return m
        best = max(want, key=lambda g: len(set(g) & have))
        m.score += 0.5 * len(set(best) & have) / len(best)     # a detached duplex is nearer a semi-detached duplex than a flat is
        if not have:
            m.diffs.append(f"its listing doesn't say whether it's a {types_phrase(want)}")
        elif set(best) & have and not (have - set(best)):     # only a qualifier is missing: "listed as a duplex; it doesn't say semi-detached"
            m.diffs.append(f"listed as a {' '.join(have_l)}; it doesn't say {' '.join(x for x in best if x not in have)}")
        else:
            m.diffs.append(f"it's a {' '.join(have_l)}, not a {types_phrase(want)}")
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
    if len(m.diffs) > 2:
        m.level = "none"                                       # three things off is not "close": it belongs in the general picture, if anywhere
    elif m.diffs:
        m.level = "close"
    return m


SAFE_AREA = re.compile(r"^[a-z0-9][a-z0-9 -]{1,40}$")


def area_filter(terms) -> Optional[str]:
    """A PostgREST or-filter for records whose location, city or title mentions one of these areas: a SUPERSET of what evaluate() accepts
    (it decides), so a search reads one area and its neighbours instead of the whole catalogue. None when a term can't go into a filter
    safely: then nothing is pre-filtered (slower, never wrong)."""
    terms = list(dict.fromkeys(t for t in terms if t))
    if not terms or len(terms) > 30 or not all(SAFE_AREA.match(t) for t in terms):
        return None
    return ",".join(f"{c}.ilike.*{t.replace(' ', '*')}*" for t in terms for c in ("location", "city", "title"))


def implied_category(req: dict, pool: list[dict], inv: Inv) -> tuple[Optional[str], str]:
    """Buy or rent, when they haven't said: the ONE category the kind they want is listed in ("land" is only ever for sale here), or the one
    their budget makes sense in (₦50m is no yearly rent for a flat in Kuje, and well within its sale prices). (category, why) or (None, "").
    Only ever a working assumption for the search: it is not saved as what they want, and the assistant is told to confirm it."""
    if req.get("category") or len(inv.categories) < 2:
        return None, ""
    want = req_groups(req)
    of_kind = [l for l in pool if l.get("category") and l.get("status", "available") == "available"
               and (not want or any(set(g) <= set(listing_types(l, inv)) for g in want))]
    locs = req.get("locations") or []
    here = [l for l in of_kind if any(_has_word(_loc_text(l), x) or _title_places(l, x) for x in locs)] if locs else []
    ls = here or of_kind
    cats = sorted({l["category"] for l in ls})
    what = types_phrase(want) if want else inv.noun
    if len(cats) == 1 and want:
        return cats[0], f"{what} is only listed for {cats[0]}"
    mx = req.get("max_price_minor")
    if not mx or len(cats) < 2:
        return None, ""
    plausible = []
    for c in cats:
        prices = sorted(l["price_minor"] for l in ls if l["category"] == c and l.get("price_minor"))
        if prices:
            lo, hi = prices[len(prices) // 10], prices[(len(prices) * 9) // 10]
            if lo / 4 <= mx <= hi * 4:                          # within a factor of four of that market's usual prices
                plausible.append(c)
    if len(plausible) == 1:
        return plausible[0], f"a budget of {fmt_money(mx, inv.currency)} fits {plausible[0]} prices for {what}, not {' or '.join(c for c in cats if c != plausible[0])}"
    return None, ""


def quality(l: dict) -> float:
    """Tie-breakers between equally good fits: a record with photos and a description makes the better first impression."""
    media = any(isinstance(x, dict) and x.get("url") for x in l.get("media") or [])
    return (0.3 if media else 0.0) + (0.1 if (l.get("description") or "").strip() else 0.0)


def rank(listings: list[dict], req: dict, inv: Inv, rejected: set) -> list[Match]:
    """Exact before close; fewer differences first; then fit (budget use, area, size, nice-to-haves) plus presentation; then the most recently
    updated (a record touched last week is likelier still on the market than one untouched for a year)."""
    out = [evaluate(l, req, inv) for l in listings if l.get("id") not in rejected]
    out = [m for m in out if m.level != "none"]
    out.sort(key=lambda m: (0 if m.level == "exact" else 1, len(m.diffs), -(m.score + quality(m.listing)),
                            -(datetime.fromisoformat(m.listing["updated_at"]).timestamp() if m.listing.get("updated_at") else 0)))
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
    if l.get("features") and not l.get("facts"):
        out.append("Features: " + ", ".join(l["features"]))
    # a property typed into the configuration carries the agency's own words for its other details (fees, estate, "Swimming pool: Yes"),
    # which say more than the matching keys ("pool, bq") and would only repeat them
    out += [f for f in l.get("facts") or [] if isinstance(f, str) and f.strip()]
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


def want_phrase(req: dict, inv: Inv) -> str:
    """What they were looking for, as a person says it: "a duplex to buy in Ikoyi"; "" when nothing was said."""
    if not has_criteria(req):
        return ""
    groups = req_groups(req)
    kind = types_phrase(groups) if groups else inv.noun
    art = "an" if kind[:1].lower() in "aeiou" else "a"
    cat = {"rent": " to rent", "sale": " to buy", "shortlet": " as a shortlet"}.get(req.get("category") or "", "")
    locs = req.get("locations") or []
    where = f" in {' or '.join(x.title() for x in locs[:2])}" if locs else ""
    return f"{art} {kind}{cat}{where}"


def context_line(ref: str, m: Match, inv: Inv) -> str:
    l = m.listing
    where = ", ".join(x for x in (l.get("location"), l.get("city")) if x)
    all_facts = public_facts(l, inv)
    notes = [f.split(":", 1)[1].strip().rstrip(".") for f in all_facts if f.startswith("Price details:")]
    facts = guards.record_text("; ".join(f for f in all_facts if not f.startswith("Price details:")), 400).rstrip(".")
    price = price_text(l, inv.currency) + (f" (the agency's price note, word for word: \"{guards.record_text(notes[0], 200)}\")" if notes else "")
    desc = guards.record_text(l.get("description") or "", 220)
    kind = " ".join(x for x in (l.get("item_type"), f"for {l['category']}" if l.get("category") else None) if x)
    sendable = [x for x in l.get("media") or [] if isinstance(x, dict) and x.get("url")]
    n = {k: sum(1 for x in sendable if (x.get("type") or "image") == k) for k in ("image", "video", "document")}
    media = ", ".join(f"{c} {w}{'s' if c != 1 else ''}" for c, w in ((n["image"], "photo"), (n["video"], "video"), (n["document"], "document")) if c)
    verdict = ("EXACT MATCH for every must-have" if m.level == "exact" else "CLOSE, NOT EXACT — " + "; ".join(m.diffs))
    extra = (f" Nice-to-haves it has: {', '.join(m.has_nice)}." if m.has_nice else "") + (f" Nice-to-haves NOT on file: {', '.join(m.missing_nice)}." if m.missing_nice else "")
    return (f"[{ref}] {guards.record_text(l['title'], 200)} — {kind or inv.noun}, {where or 'area not stated'} — {price}. {verdict}.{extra}"
            f" Facts: {facts or 'none beyond the above'}. {desc} [{media + ' on file (share_listing sends them)' if media else 'no photos/videos/documents on file'}]")


# ── the capability ─────────────────────────────────────────────────────────────
_VOCAB: dict[str, tuple[float, set]] = {}
VOCAB_TTL = 120.0
# a search the assistant is NOT doing: it has every record in front of it. "I'll confirm with the team" (a detail not on file) stays allowed.
NARRATION = [r"\b(i|we)\s*(can|could|will|'ll|shall|would be happy to|am going to|'m going to)\s+(also\s+)?(look|search|hunt|source|scout|explore|"
             r"find (you )?(something|some|other|more|options|a)|check (for|other|nearby|surrounding|more|what else|around))\b",
             r"\b(let me|allow me to|i'?ll go ahead and)\s+(look|search|hunt|source|scout|explore|find (you )?(something|some|other|more|options)|"
             r"check (for|other|nearby|surrounding|more|what else|around))\b",
             r"\bforward(ing)? (your|the|this) (request|requirements?|details|enquiry|inquiry|search)\b",
             r"\b(pass|send)(ing)? (your|the|this) (request|requirements?|search) (on |over )?to\b",
             r"\b(source|scout)\s+(for\s+)?(suitable|some|more|other|options|properties)\b",
             r"\b(explore|check|look (at|into|around)|search|consider)\s+(the\s+)?(nearby|surrounding|neighbou?ring|close-?by|other)\s+(areas?|locations?|neighbou?rhoods?|estates?)\b",
             r"\b(something|options?|properties|listings?|one)\s+(near|close to)\s+(you|your (area|location))\b",
             r"\bkeep an eye out\b", r"\b(get|come) back to you (with|once) (some|more|options|listings|properties|what)\b"]
INTERNAL_WORDS = re.compile(r"\b(public|live|internal|verified)\s+(listings?|inventory|records?|database)\b", re.I)
NEGATED = re.compile(r"\b(don'?t|do not|doesn'?t|does not|didn'?t|no|not|isn'?t|aren'?t|without|couldn'?t|can'?t|cannot|haven'?t|none)\b", re.I)
PHOTO_WORDS = re.compile(r"\b(photos?|pictures?|pics?|images?|videos?|see (it|inside|the inside|the interior|how it looks)|look inside|what it looks like)\b", re.I)
# the card has already gone out above the reply: "I'll send the details" under it is narration of something done
SEND_TALK = [r"\b(i'?ll|i will|let me|i'?m|i am|i'?m going to|i shall)\s+(now\s+|go ahead and\s+)?(send|sending|share|sharing|forward|forwarding)\b"]
# talk about the system instead of the answer ("No other charges are listed", "the listing doesn't say"): a detail not on file is confirmed with the team
RECORD_TALK = [r"\b(isn'?t|is not|aren'?t|are not|no (?:other |extra |additional |further |more )?[a-z]+ (?:is|are))\s+(listed|mentioned|stated|specified|indicated)"
               r"(\s+(in|on)\s+(the|our|its)\s+(listing|record|records|card|file|details))?\s*([.!,;]|$)",
               r"\b(the|this|our|its) (listing|record|card|file|database|system)s? (doesn'?t|does not|don'?t|do not) (say|mention|specify|list|include|show|state)\b",
               r"\bour (records|system|database|listings?) (show|shows|say|says|indicate|indicates)\b"]
OVERVIEW_ALL = 12               # "what do you have?": up to this many are all named; more get a picture and five different ones


def forget_vocab(tenant_id: str) -> None:
    _VOCAB.pop(tenant_id, None)


class _Share(BaseModel):
    ref: str


class _Ref(BaseModel):
    ref: str


class _Req(BaseModel):
    @field_validator("item_types", "locations", "must_have_features", "nice_to_have_features", "clear", mode="before", check_fields=False)
    @classmethod
    def _one_is_a_list(cls, v):
        if isinstance(v, str):
            return [x.strip() for x in re.split(r"\s*(?:,|/|\bor\b)\s*", v) if x.strip()] or None
        return v

    category: Optional[str] = None
    item_types: Optional[list[str]] = None
    locations: Optional[list[str]] = None
    max_budget: Optional[str] = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    must_have_features: list[str] = Field(default_factory=list)
    nice_to_have_features: list[str] = Field(default_factory=list)
    clear: list[str] = Field(default_factory=list)
    who_for: Optional[str] = None          # "self" | "client"
    purpose: Optional[str] = None          # why they need it, in a few words ("family of five, kids' school in Yaba")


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

    @property
    def items(self) -> Optional[list[dict]]:
        """The records themselves, when they come with the configuration (properties typed into it: config_engine/offerings_inventory.py)
        instead of the listings table. Small catalogues, searched in memory with the same rules."""
        return self.config.get("items") if self.config.get("source") == "offerings" else None

    async def _vocab(self, turn) -> set:
        hit = _VOCAB.get(turn.tenant_id)
        if hit and time.monotonic() - hit[0] < VOCAB_TTL and self.items is None:
            return hit[1]
        words: set = set()
        for k, vs in self.inv.nearby.items():
            words.add(k); words.update(vs)

        def add(r: dict) -> None:
            for f in ("location", "city"):
                v = _norm(r.get(f))
                if v and len(v) >= 3:
                    words.add(v)
                    for part in re.split(r"\s*[,/]\s*", v):
                        if len(part) >= 3:
                            words.add(part)

        if self.items is not None:
            for r in self.items:
                add(r)
            _VOCAB[turn.tenant_id] = (time.monotonic(), words)
            return words
        start = 0
        while start < 20_000:                                   # paged: a PostgREST page is capped at 1,000 rows
            rows = (await turn.db.table("listings").select("location, city").neq("status", "archived").range(start, start + 999).execute()).data or []
            for r in rows:
                add(r)
            if len(rows) < 1000:
                break
            start += 1000
        _VOCAB[turn.tenant_id] = (time.monotonic(), words)
        return words

    async def _by_ids(self, turn, ids: list[str]) -> dict[str, dict]:
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return {}
        if self.items is not None:
            return {r["id"]: r for r in self.items if r["id"] in ids}
        rows = (await turn.db.table("listings").select("*").in_("id", ids).execute()).data or []
        return {r["id"]: r for r in rows}

    @property
    def cap(self) -> int:
        return int(self.config.get("max_candidates", 1000))

    async def _candidates(self, turn, req: dict, *, any_price: bool = False, in_area: bool = True) -> list[dict]:
        """Available records of the wanted category. Within budget (+ tolerance) for the match list; at ANY price for the overview of
        what else there is (see recommend.py), which is only read when nothing fits exactly. When they named areas, only records that
        mention those areas or the ones next to them are read (in_area=False: all areas, for "the same thing elsewhere"). The lead
        simulation showed why: with 1,800 listings the newest 1,000 of a category left matches in the asked-for area unread."""
        inv = self.inv
        if self.items is not None:
            return self._candidates_in_memory(req, any_price=any_price, in_area=in_area)
        q = turn.db.table("listings").select("*").eq("status", "available")
        if req.get("category"):
            q = q.eq("category", req["category"])
        if req.get("max_price_minor") and not any_price:
            q = q.lte("price_minor", int(req["max_price_minor"] * (1 + inv.price_tolerance)))
        locs = req.get("locations") or []
        if in_area and locs:
            f = area_filter([*locs, *(n for x in locs for n in inv.nearby.get(x, [])), *(n for x in locs for n in inv.around.get(x, []))])
            if f:
                q = q.or_(f)
        return (await q.order("updated_at", desc=True).limit(self.cap).execute()).data or []

    def _candidates_in_memory(self, req: dict, *, any_price: bool, in_area: bool) -> list[dict]:
        """_candidates over the configuration's own records: the same filters (evaluate() still decides)."""
        inv = self.inv
        out = [r for r in self.items or [] if r.get("status", "available") == "available"]
        if req.get("category"):
            out = [r for r in out if r.get("category") == req["category"]]
        if req.get("max_price_minor") and not any_price:
            cap = int(req["max_price_minor"] * (1 + inv.price_tolerance))
            out = [r for r in out if r.get("price_minor") is not None and r["price_minor"] <= cap]
        locs = req.get("locations") or []
        if in_area and locs:
            terms = [*locs, *(n for x in locs for n in inv.nearby.get(x, [])), *(n for x in locs for n in inv.around.get(x, []))]
            out = [r for r in out if any(_has_word(_norm(" ".join(str(r.get(c) or "") for c in ("location", "city", "title"))), t) for t in terms)]
        return out[: self.cap]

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

    async def _forget_search_slots(self, turn) -> None:
        """The qualification answers that describe the SEARCH (budget, area, buy/rent, kind, size), removed on "start over"."""
        specs = ((turn.config.capabilities.get("qualification") or {}).get("slots") or [])
        attrs = dict(turn.contact.get("attributes") or {})
        slots = dict(attrs.get("slots") or {})
        search = {s.get("name") for s in specs if s.get("type") == "money"
                  or re.search(r"location|area|city|neighbou?rhood|budget|price|transaction|category|rent|buy|type|interest|bedroom|size|property", s.get("name") or "", re.I)}
        if not any(k in slots for k in search):
            return
        attrs["slots"] = {k: v for k, v in slots.items() if k not in search}
        turn.contact["attributes"] = attrs
        await turn.store.set_contact(turn.contact["id"], attributes=attrs)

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
            shown_rows = await self._by_ids(turn, [*mem.get("shown", []), mem.get("focus")])
            shown = [shown_rows[i] for i in mem.get("shown", []) if i in shown_rows]
            p = parse_message(turn.text, inv, vocab, req, shown=[*shown, *(r for i, r in shown_rows.items() if i not in mem.get("shown", []))])
            # resolve "the second one" / "the Sangotedo one" / "that one"
            target = None
            if p.ordinal is not None and shown:
                idx = len(shown) - 1 if p.ordinal == -1 else p.ordinal - 1
                target = shown[idx] if 0 <= idx < len(shown) else None
            elif p.pick and p.pick in shown_rows:
                target = shown_rows[p.pick]
            elif p.ambiguous:
                target = None                                   # "the Ajah one" with two in Ajah: ask which, never guess
            elif mem.get("focus") in shown_rows:
                target = shown_rows[mem["focus"]]
            elif len(shown) == 1:
                target = shown[0]
            if p.reject and target:
                mem["rejected"] = list(dict.fromkeys([*mem.get("rejected", []), target["id"]]))
                if mem.get("focus") == target["id"]:
                    mem["focus"] = None
                target = None
            elif target and (p.ordinal is not None or p.pick or p.about_focus):
                mem["focus"] = target["id"]
            # while "the Ajah one" could mean two options, none of them is "being discussed" (the model must ask, not carry on with the old one)
            focus = shown_rows.get(mem.get("focus")) if mem.get("focus") and not p.ambiguous else None
            # relative changes need a reference point: the property under discussion, else the current requirement
            if p.bigger and (consult.who_for_in(turn.text) or re.search(r"\b(family|kids|children|relocat\w*|wife|husband|parents|household)\b", turn.text or "", re.I)):
                p.bigger = False                       # "it's for me, my family needs more space" says why, it doesn't ask for a bigger one
            if p.bigger:
                num = next((a for a in inv.attributes if a.get("type") == "number" and a.get("match") == "min" and a.get("words")), None)
                if num:
                    base = _num(((focus or {}).get("attributes") or {}).get(num["name"])) or float((req.get("attrs") or {}).get(num["name"], {}).get("value") or 0)
                    if base:
                        req.setdefault("attrs", {})[num["name"]] = {"value": base + 1}; p.changed.append(f"{num['name']}={base + 1:g}")
            if p.cheaper:
                mx = req.get("max_price_minor")
                if (focus or {}).get("price_minor"):
                    new = int(focus["price_minor"] * 0.9)
                    new = min(new, mx) if mx else new
                elif mx and any((r.get("price_minor") or mx + 1) <= mx for r in shown_rows.values()):
                    new = int(mx * 0.9)                        # they saw options within the budget and want cheaper still
                else:
                    new = None                                 # everything they saw was already above the budget they gave: it stands
                if new and new != mx:
                    req["max_price_minor"] = new; p.changed.append("budget lowered")
            await self._sync_to_slots(turn, req, mem)
            if p.reset:
                # "no, I want to start over" kept Lekki (demo review, Dec 2026): the details recorded for the old search go too, and the options
                # shown. Who it's for and why stay: that is about the person, not the search.
                mem["shown"], mem["focus"], mem["snap"], mem["asks"] = [], None, {}, 0
                mem.pop("shown_any", None)
                await self._forget_search_slots(turn)
                turn.scratch["listing_reset"] = True
            # who it is for and why they need it (capabilities/consult.py): the customer's own words, kept for the whole chat
            who = consult.who_for_in(turn.text)
            if who and mem.get("who") != who:
                mem["who"] = who; p.changed.append("for a client" if who == "client" else "for themselves")
            purpose = consult.purpose_in(turn.text)
            if purpose and not mem.get("purpose") and mem.get("who") != "client":
                mem["purpose"] = purpose
            # buy or rent not said: search the one market the kind (or the budget) points to, and say so (never saved as what they want)
            eff, implied, why, pool_all = req, None, "", None
            if has_criteria(req) and not req.get("category") and len(inv.categories) > 1:
                pool_all = await self._candidates(turn, req, any_price=True)              # the area (and next to it) at any price
                implied, why = implied_category(req, pool_all, inv)
                if implied:
                    eff = {**req, "category": implied}
            cands = await self._candidates(turn, eff) if has_criteria(req) else []
            partial = len(cands) >= self.cap                    # more records fit the filters than were read: counts are "at least"
            matches = rank(cands, eff, inv, set(mem.get("rejected") or [])) if has_criteria(req) else []
        except Exception as e:
            await turn.events.warn("LISTINGS_LOOKUP_FAILED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, error=str(e)[:200])
            return (f"{inv.noun.upper()} SEARCH: unavailable right now — do not describe, price or promise any {inv.noun}; "
                    "say you'll check and get back to them, or offer to have a person follow up.")
        turn.scratch["listing_state"] = {"req": req, "mem": mem, "changed": p.changed}
        from hooze.capabilities import recommend          # it builds on this module
        exact = [m for m in matches if m.level == "exact"]
        close = [m for m in matches if m.level == "close"]
        shown_exact = recommend.pick_varied(exact, 4, inv)    # out of many, four that differ from each other (the best one always first)
        top = (shown_exact + close[: max(2, 5 - len(shown_exact))])[:5]
        instead: list[str] = []
        closest: list[Match] = []
        floor: Optional[str] = None
        if has_criteria(req) and not exact:
            try:                                              # a general picture of what IS there; a failure here never costs the match list
                if pool_all is not None:
                    pool = [l for l in pool_all if not implied or l.get("category") == implied]
                else:
                    pool = cands if not req.get("max_price_minor") else await self._candidates(turn, eff, any_price=True)
                away_partial = False
                if eff.get("locations"):                          # "the same thing within budget, elsewhere" needs the other areas too
                    away = await self._candidates(turn, eff, in_area=False)
                    away_partial = len(away) >= self.cap
                    seen = {l["id"] for l in pool}
                    pool = pool + [l for l in away if l["id"] not in seen]
                instead = recommend.no_match_block(pool, eff, inv, rejected=set(mem.get("rejected") or []), describe=describe_req,
                                                   partial=away_partial)
                # the closest REAL options, from everything of this kind (any area, any price): named, with what is different
                wide = await self._candidates(turn, eff, any_price=True, in_area=False)
                seen = {l["id"] for l in wide}
                everything = wide + [l for l in pool if l["id"] not in seen]
                rejected_ids = set(mem.get("rejected") or [])
                closest = recommend.closest_options(everything, eff, inv, rejected=rejected_ids, known=close)
                floor = recommend.lowest_price_line([l for l in everything if l["id"] not in rejected_ids], eff, inv)
            except Exception as e:
                await turn.events.warn("LISTINGS_OVERVIEW_FAILED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, error=str(e)[:200])
        refs: dict[str, dict] = {}
        verdicts: dict[str, Match] = {}
        lines = [f"{inv.noun.upper()} SEARCH (from the agency's live inventory; ONLY these records exist for you — never describe, price or promise anything else):"]
        lines.append("CUSTOMER WANTS: " + (describe_req(req, inv) or "nothing specific yet — find out what they need (one question at a time)."))
        if p.changed:
            lines.append("Updated from their latest message: " + ", ".join(p.changed) + ".")
        if implied:
            # "land is only listed for sale": there is nothing to ask (the live run asked "are you looking to buy the land?" anyway).
            # A budget-based guess can still be wrong, so that one may be checked in passing.
            settled = f" is only listed for {implied}" in why
            lines.append(f"NOT SAID which of {' / '.join(inv.categories)}: searched {implied.upper()} only, because {why}. "
                         + (f"Nothing to check: don't ask whether it's {' or '.join(inv.categories)}." if settled
                            else "If it matters, check it lightly as you answer; don't hold the answer back for it."))
        if p.reset:
            lines.append("THEY STARTED OVER: the earlier search (area, budget, kind) is gone. Don't bring any of it back unless they say it again; "
                         "ask what they're looking for now, in one question, or answer what they just asked.")
        if p.unknown_place:
            lines.append(f"AREA WITH NO RECORDS: they asked for \"{guards.record_text(p.unknown_place, 40)}\", and no {inv.noun} on file is there (it may not be "
                         "covered, or be spelled differently). Say so plainly, never suggest you have something there, and offer the picture below. "
                         "You don't know where it is or what is near it: call the areas below \"other areas\", never \"nearby\".")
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
        lead = consult.mode(mem, req, text=turn.text, criteria=has_criteria(req))
        turn.scratch["lead_mode"] = lead
        turn.scratch["lead_purpose"] = mem.get("purpose")
        holding = lead in ("ask_who", "consult")             # this message asks who / why first: the options are for the next one
        if has_criteria(req):
            if exact:
                lines.append(f"MATCHES ({'at least ' if partial else ''}{len(exact)} exact, {len(close)} close):")
                summary = recommend.many_summary(exact, inv, partial=partial)
                if summary:
                    lines.append(summary)
                for m in top:
                    lines.append(context_line(add(m), m, inv))
            elif closest:
                # nothing fits: the assistant takes charge with the closest REAL options (demo review, Dec 2026: it offered to "check surrounding
                # areas" and "find something near you with the same budget" while it already had the full list)
                lines.append(f"MATCHES: none exact — no available {inv.noun} meets every requirement.")
                lines.append("CLOSEST WE HAVE — real records, nearest first; name these, each with how it differs:")
                for m in closest:
                    m.level = "close"
                    lines.append(context_line(add(m), m, inv))
                if floor:
                    lines.append(floor)
                lines += instead
                lines.append(("WHEN YOU PRESENT (NOT in this message: first the question under HOW TO LEAD THIS TURN) — " if holding else "") + recommend.TAKEOVER)
            else:
                lines.append(f"MATCHES: none. No available {inv.noun} meets these requirements — do not invent options.")
                kinds = recommend.inventory_at_a_glance(await self._candidates(turn, empty_req(), any_price=True, in_area=False), inv)
                lines.append(f"NOTHING CLOSE: we have no {inv.noun} of this kind ({describe_req(req, inv)}), not even with one requirement changed. "
                             "Say so plainly in one line, then tell them what we DO have" + (f" ({kinds})" if kinds else "")
                             + " and ask ONE question: would any of that work for them. Never offer to search, look around or check other areas.")
        if shown:
            lines.append("LAST OPTIONS SHOWN TO THE CUSTOMER, in order (\"the first one\" = 1):")
            for i, l in enumerate(shown, 1):
                m = evaluate(l, req, inv) if l.get("status") == "available" else Match(l, "none")
                r = add(m)
                status = "" if l.get("status") == "available" else f" — NO LONGER AVAILABLE ({l.get('status')}): tell them, don't offer it"
                lines.append(f"  {i}) [{r}] {guards.record_text(l['title'], 200)} — {price_text(l, inv.currency)}{status}" + (" [REJECTED by the customer]" if l["id"] in (mem.get("rejected") or []) else ""))
        if focus:
            m = evaluate(focus, req, inv) if focus.get("status") == "available" else Match(focus, "none")
            r = add(m)
            lines.append(f"BEING DISCUSSED NOW: [{r}] {guards.record_text(focus['title'], 200)} — {price_text(focus, inv.currency)}. "
                         + ("" if focus.get("status") == "available" else f"It is NO LONGER AVAILABLE ({focus.get('status')}) — say so and offer the closest alternatives. "))
            lines.append("  On file: " + (guards.record_text("; ".join(public_facts(focus, inv)), 400) or "no extra details") + ". " + guards.record_text(focus.get("description") or "", 400))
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
        if p.ambiguous:
            fits = []
            for i in p.ambiguous:
                l = shown_rows.get(i)
                if l:
                    fits.append(f"[{add(evaluate(l, req, inv) if l.get('status') == 'available' else Match(l, 'none'))}] {guards.record_text(l['title'], 120)}")
            lines.append(f"WHICH ONE? They said \"the {guards.record_text(p.ref_words, 60)}\", which fits more than one option they were shown: "
                         + "; ".join(fits) + ". Ask which one they mean, by its title. Don't pick one for them.")
        if lead == "present_now" and not has_criteria(req):
            try:
                everything = [l for l in await self._candidates(turn, empty_req(), any_price=True, in_area=False) if l["id"] not in set(mem.get("rejected") or [])]
            except Exception:
                everything = []
            if everything:
                lines.append(f"INVENTORY AT A GLANCE ({len(everything)} available): {recommend.inventory_at_a_glance(everything, inv)}.")
                few = everything if len(everything) <= OVERVIEW_ALL else [m.listing for m in recommend.pick_varied([Match(l, 'exact') for l in everything], 5, inv)]
                lines.append("ALL OF THEM:" if len(everything) <= OVERVIEW_ALL else "FIVE DIFFERENT ONES TO START WITH (never claim this is everything):")
                for l in few:
                    lines.append(f"  [{add(Match(l, 'exact'))}] {guards.record_text(l['title'], 160)} — " + ", ".join(x for x in (l.get("item_type"), f"for {l['category']}" if l.get("category") else None, recommend.area_of(l)) if x)
                                 + f" — {price_text(l, inv.currency)}")
        on_offer = {m.listing["id"] for m in (top if exact else closest)} if has_criteria(req) else set()
        from hooze.capabilities.knowledge import ASKS_TO_SEE
        if on_offer and on_offer <= set(mem.get("shown") or []) and lead != "present_now" and not p.reset and not ASKS_TO_SEE.search(turn.text or ""):
            lines.append("ALREADY SHOWN: they saw every one of these options in your last message. Don't list them again. Answer what they just "
                         "said, refer to an option in a few words if you need to (\"the Ajah duplex\"), then ONE question that would change what fits "
                         "(budget, area or type). If nothing we have can work for them, say so plainly, pass their exact requirement to the team "
                         "with note_for_team and tell them you have — never offer to search.")
        lines += consult.directive(lead, mem, has_options=bool(exact or closest), nothing_fits=bool(has_criteria(req) and not exact))
        lines.append("RULES: Present EXACT matches as matches. A CLOSE one is never 'a match' or 'perfect': name exactly how it differs and ask if they'd "
                     "consider it. To show photos/details propose share_listing with its ref. When they change what they want, propose update_requirements. "
                     "When they turn one down, propose reject_listing. When you list options, write each title exactly as shown. Book a viewing only for an available record.")
        turn.scratch["listing_refs"] = refs
        turn.scratch["listing_verdicts"] = verdicts
        turn.scratch["listing_focus"] = focus
        turn.scratch["listing_has_exact"] = bool(exact)
        turn.scratch["listing_has_close"] = bool(close or closest)
        return "\n".join(lines)

    def tools(self) -> list[Tool]:
        inv_noun = self.config.get("noun") or "listing"

        async def share_listing(turn, args: _Share) -> ToolResult:
            if guards.is_pure_greeting(turn.text):
                # "Hello" days later got the last property pitched again (demo review, Dec 2026): a greeting asks for nothing
                return ToolResult(ok=False, internal_error="not shared: the customer only said hello")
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
            from hooze.capabilities.knowledge import ASKS_TO_SEE
            sent_at = dict(st["mem"].get("shared_at") or {})
            last, now = sent_at.get(fresh["id"]), self.ctx.clock()
            if last and not ASKS_TO_SEE.search(turn.text or "") and (now - datetime.fromisoformat(last)).total_seconds() < float(self.config.get("reshare_after_hours", 24)) * 3600:
                # the same full card again, unasked, is a brochure, not a conversation; asked again ("can I see the pictures again?"), it is sent
                return ToolResult(ok=False, internal_error=f"card for {fresh['id']} already shared recently")
            m = evaluate(fresh, st["req"], inv)
            await turn.out.text(card_text(fresh, inv, m), meta={"kind": "listing_card", "listing_id": fresh["id"]}, typing=False)
            sent_at[fresh["id"]] = now.isoformat()
            st["mem"]["shared_at"] = dict(sorted(sent_at.items(), key=lambda kv: kv[1])[-20:])
            turn.scratch["listing_state"] = st
            sendable = [m for m in fresh.get("media") or [] if isinstance(m, dict) and m.get("url")]    # a website photo that couldn't be copied has no link
            for med in sendable[: int(self.config.get("max_media", 4))]:
                await turn.out.media(med["url"], med.get("type", "image"))
            if not [x for x in sendable if (x.get("type") or "image") in ("image", "video")] and PHOTO_WORDS.search(turn.text or ""):
                turn.scratch.setdefault("shared_without_photos", []).append(fresh["title"])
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
                    if k == "item_types":
                        req["type_groups"] = []
                elif k in (req.get("attrs") or {}):
                    req["attrs"].pop(k); changed.append(f"cleared {k}")
            if args.category:
                c = inv.canon(inv.categories, args.category)
                (req.__setitem__("category", c), changed.append(f"category={c}")) if c else rejected.append("category")
            if args.item_types is not None:
                # each entry is one alternative; "semi-detached duplex" is one alternative that must match in full
                groups = [g for x in args.item_types for g in type_groups_in(x, inv)]
                rejected += [x for x in args.item_types if not type_groups_in(x, inv)]
                set_wanted_types(req, groups)
                changed.append("type=" + "/".join(" ".join(g) for g in req["type_groups"]) if req["type_groups"] else "any type")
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
            who = _norm(args.who_for or "")
            if who:
                w = "client" if re.search(r"client|someone|behalf|agent|broker|customer|boss|other", who) else "self" if re.search(r"self|me|my|own|personal|them", who) else None
                if w:
                    st["mem"]["who"] = w; changed.append(f"who_for={w}")
                else:
                    rejected.append("who_for")
            if (args.purpose or "").strip():
                st["mem"]["purpose"] = " ".join(args.purpose.split())[:160]; changed.append("purpose")
            await self._sync_to_slots(turn, req, st["mem"])
            return ToolResult(data={"changed": changed, "rejected": rejected, "now": describe_req(req, inv)})

        return [
            Tool("share_listing", f"send the full card + photos of ONE {inv_noun} from the {inv_noun.upper()} SEARCH block (by its ref, e.g. L2) when the customer "
                 "asks to see it, asks for its photos/details/link, or agrees to see it", _Share, share_listing, self.name),
            Tool("update_requirements", f"record a change to what the customer wants in a {inv_noun} that the CUSTOMER WANTS line doesn't show yet "
                 "(category, item_types, locations, max_budget, attributes like {\"bedrooms\": 3}, must_have_features, nice_to_have_features, clear=[...]), "
                 "who_for (\"self\" or \"client\") once they say who it's for, purpose (why they need it, a few words) once they tell you",
                 _Req, update_requirements, self.name),
            Tool("reject_listing", f"the customer said no to one {inv_noun} (by ref): it won't be offered again", _Ref, reject_listing, self.name),
        ]

    def takeover_text(self, turn, lead_in: bool = True) -> Optional[str]:
        """A reply written by CODE from this turn's search: the best options (or, when nothing fits, the closest) by title, price and what is
        different. Used when a guard had to remove everything the model wrote (a hand-off promise, narration), so the customer still gets
        the walk-through instead of an apology or silence. None when the search had nothing to offer."""
        refs, verdicts = turn.scratch.get("listing_refs") or {}, turn.scratch.get("listing_verdicts") or {}
        inv = self.inv
        exact = [(r, m) for r, m in verdicts.items() if m.level == "exact"]
        picks = (exact or [(r, m) for r, m in verdicts.items() if m.level == "close"])[:3]
        if not picks:
            return None
        rows = []
        for _, m in picks:
            l = m.listing
            diff = f" — {m.diffs[0]}" if m.level == "close" and m.diffs else ""
            rows.append(f"• *{l['title']}*, {price_text(l, inv.currency)}{diff}")
        head = ("Here's what we have that fits:" if exact else "We don't have exactly that right now, but let me walk you through the closest we have:") \
            if lead_in else ("Here's what fits:" if exact else "The closest we have:")
        return head + "\n" + "\n".join(rows) + "\nWhich of these would you like a closer look at?"

    def check_reply(self, turn, reply: str, results: list) -> Optional[str]:
        """Three things the customer must never read. A CLOSE alternative called a match. Narration of a search the assistant isn't doing
        ("I can look for...", "let me explore nearby areas", "I'll forward your request to source options": demo review, Dec 2026; it had the
        whole list in front of it). Internal words ("public listings"). What is removed is replaced by the real options when nothing else is left."""
        out, changed = reply, False
        if not turn.scratch.get("listing_has_exact") and turn.scratch.get("listing_has_close"):
            pats = [r"\b(perfect|exact|ideal|great)\s+(match|fit)\b", r"\bexactly what you('| a)re\b", r"\b(meets|ticks|checks) (all|every)\b",
                    r"\ball (of )?your (requirements|criteria|boxes)\b"]
            # "We don't have an exact match for..." says the opposite and is the line the customer most needs (live check, Dec 11)
            claims = [x for x in guards._sentences(out) if any(re.search(p, x, re.I) for p in pats) and not NEGATED.search(x)]
            if claims:
                cleaned = guards.without(out, claims)
                out = cleaned if guards.has_words(cleaned) else "I don't have an exact match for everything you asked for, but I have close options — want me to show you how they differ?"
                changed = True
        if any(re.search(p, out, re.I) for p in NARRATION):
            cleaned = guards.strip_sentences(out, NARRATION)
            holding = turn.scratch.get("lead_mode") in ("ask_who", "consult")
            titles = [_norm(l["title"]) for l in (turn.scratch.get("listing_refs") or {}).values()]
            names_one = any(t and t in _norm(cleaned) for t in titles)
            walk = None if holding or names_one else self.takeover_text(turn, lead_in=not guards.has_words(cleaned))
            out = (f"{cleaned}\n\n{walk}" if guards.has_words(cleaned) else walk) if walk else cleaned
            if not guards.has_words(out):
                out = "Tell me a little more about what matters most to you, and I'll show you the best options we have."
            changed = True
            turn.scratch["narration_removed"] = True
        if turn.scratch.get("listings_shared") and any(re.search(p, out, re.I) for p in SEND_TALK):
            out, changed = guards.strip_sentences(out, SEND_TALK), True
        if any(re.search(p, out, re.I) for p in RECORD_TALK):
            kept = guards.strip_sentences(out, RECORD_TALK)
            out, changed = (f"{kept} I'll confirm that with the team." if guards.has_words(kept) else "I'll confirm that with the team for you."), True
        no_photos = turn.scratch.get("shared_without_photos") or []
        if no_photos and not re.search(r"\b(no|don'?t have( any)?|haven'?t got|without)\s+(\w+\s+)?(photos?|pictures?|pics|images|videos?)\b", out, re.I):
            line = f"We don't have photos of *{no_photos[0]}* on file yet, so I've asked the team to send some. Everything else we have on it is above."
            last = (guards._sentences(out) or [""])[-1]
            if last.endswith("?") and out.rstrip().endswith(last):        # the reply's closing question stays last
                out = f"{out.rstrip()[: -len(last)].rstrip()}\n\n{line}\n\n{last}".strip()
            else:
                out = f"{out}\n\n{line}" if guards.has_words(out) else line
            changed = True
        from hooze.runtime.prompt import returning_hello
        if returning_hello(turn):
            st = turn.scratch.get("listing_state") or {}
            want = want_phrase(st.get("req") or {}, self.inv)
            titles = [_norm(l["title"]) for l in (turn.scratch.get("listing_refs") or {}).values() if l.get("title")]
            if want or any(t and t in _norm(out) for t in titles) or "?" not in out:
                # "Hello" days later: welcome them back and pick up where they left off, written by code: the model pitched properties
                # on every such hello in the demo chats and in both live checks, whatever the prompt said
                from hooze.runtime.prompt import clean_name
                name = (clean_name((turn.contact or {}).get("display_name")) or "").split(" ")[0]
                out = (f"Welcome back{', ' + name if name and name.lower() != 'unknown' else ''}! "
                       + (f"Are you still looking for {want}, or has anything changed?" if want else "What can I help you with today?"))
                changed = True
        cleaned = INTERNAL_WORDS.sub(lambda m: m.group(2), out)
        if cleaned != out:
            out, changed = cleaned, True
        return out if changed else None

    async def after_turn(self, turn) -> None:
        handoff = (turn.capabilities or {}).get("handoff")
        for title in turn.scratch.get("shared_without_photos") or []:
            if handoff and hasattr(handoff, "note_for_team"):
                await handoff.note_for_team(turn, f"Customer asked for photos of \"{title}\"; there are none on file. Please send some to them.")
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
        new_mem = consult.after_reply(mem, reply=turn.scratch.get("reply_text") or "", showed=bool(order), m=turn.scratch.get("lead_mode"))
        mem.clear(); mem.update(new_mem)
        attrs = dict(turn.contact.get("attributes") or {})
        if attrs.get("listing_req") == req and attrs.get("listing_mem") == mem:
            return
        if "listing_req" not in attrs and req == empty_req() and mem == {"shown": [], "focus": None, "rejected": [], "snap": {}}:
            return                                                   # nothing learnt yet: nothing about the customer is written
        attrs["listing_req"], attrs["listing_mem"] = req, mem
        turn.contact["attributes"] = attrs
        try:
            await turn.store.set_contact(turn.contact["id"], attributes=attrs)
        except Exception as e:
            await turn.events.warn("LISTING_MEMORY_SAVE_FAILED", tenant_id=turn.tenant_id, error=str(e)[:160])
