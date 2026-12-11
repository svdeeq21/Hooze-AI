"""Recommendations over the live inventory: what to say when nothing fits, and which few to show when a lot fits.

A customer asks for "land in Kuje for ₦50m". The agency has no land in Kuje at that price. An assistant that only says "sorry, nothing"
loses the lead; one that offers a random duplex sounds like a bot that didn't listen. A good agent does this instead:

    "We don't have land in Kuje at ₦50m right now. Land there starts at about ₦70m. Within ₦50m there's land in Lugbe and Karshi.
     And if you're open to a house in Kuje, we have options from ₦150m to ₦300m: semi-detached and detached duplexes, 3–5 bedrooms,
     some with a pool. Which way would you like to go?"

That is what this module computes, from the records only:

  NEAREST NEIGHBOURS BY RELAXING ONE THING AT A TIME. The request is re-run over every available record (same category: a renter is
  never pointed at a sale) with ONE requirement dropped: the budget, the area, the type, the size (number attributes), the must-have
  features. Each relaxation that finds something becomes one line ("land in Kuje at a higher budget: 3, from ₦70m"). The smallest stretch
  comes first, so the customer hears the closest alternative first.

  AN AREA OVERVIEW, NOT A LIST. Everything available in the area they asked for, cut into price bands at the natural gaps in price
  (land at ₦70–95m and houses at ₦150–300m become two bands, not one smeared range). Each band says what money buys there: the types,
  the range of the headline number (bedrooms in the real-estate preset), the features most of them share. Counts and ranges, never a
  title or a ref: the customer gets the picture first and picks a direction; specific listings come after.

  ROBUST AT 10, 50 OR 500 IN AN AREA. Everything is counted, so the prompt stays the same size however many records there are. Price ranges
  for eight or more records also give the typical range (10th to 90th percentile), so one ₦2bn mansion doesn't make "₦150m–₦2bn" the
  story. Types, features and areas are capped to the most common few.

  VARIETY WHEN MANY FIT. Forty exact matches in Lekki: the four shown are picked for relevance AND difference (maximal marginal relevance
  over type, area and price), so the customer sees a spread instead of four near-identical flats in one estate, and the assistant is told to
  ask one narrowing question instead of reading out a catalogue.

Nothing here knows about real estate. Types, attributes, features and nearby areas come from the inventory configuration; the noun comes
from it too. Staff-only attributes are never read.
"""
from __future__ import annotations
import math
from collections import Counter
from typing import Callable, Iterable, Optional

from hooze.capabilities.listings import (Inv, Match, _has_word, _loc_text, _norm, _num, _title_places, _truthy, evaluate, listing_types, quality,
                                        req_groups, types_phrase)
from hooze.payments.base import fmt_money

MAX_LINES = 9                  # relaxations + area bands: enough for a full picture, small enough for a WhatsApp-length answer
MANY_EXACT = 6                 # from this many exact matches on, the assistant gets a summary and is told to narrow down
TOP_TYPES, TOP_FEATURES, TOP_AREAS = 3, 4, 4
PER = {"year": "/year", "month": "/month", "week": "/week", "night": "/night"}


# ── formatting ──────────────────────────────────────────────────────────────
def short_money(minor: Optional[int], currency: str) -> str:
    """₦150m, ₦1.25bn, ₦850k: how people say prices out loud, and short enough for a range."""
    if minor is None:
        return "price on request"
    sym = fmt_money(0, currency)[:-1]
    v = minor / 100
    for div, suf in ((1e9, "bn"), (1e6, "m"), (1e3, "k")):
        if v >= div:
            x = v / div
            s = f"{x:.2f}" if x < 10 else f"{x:.1f}" if x < 100 else f"{x:.0f}"
            return f"{sym}{s.rstrip('0').rstrip('.') if '.' in s else s}{suf}"
    return f"{sym}{v:,.0f}"


def _price_range(prices: list[int], currency: str, per: str = "") -> str:
    p = sorted(prices)
    if not p:
        return ""
    f = lambda x: short_money(x, currency) + per
    out = f(p[0]) if p[0] == p[-1] else f"{f(p[0])}–{f(p[-1])}"
    if len(p) >= 8:                                     # one unusual record must not become the story
        lo, hi = p[int(len(p) * 0.1)], p[max(0, math.ceil(len(p) * 0.9) - 1)]
        if (lo, hi) != (p[0], p[-1]) and lo < hi:
            out += f", most {f(lo)}–{f(hi)}"
    return out


def _num_range(vals: list[float], label: str) -> str:
    v = sorted(x for x in vals if x is not None)
    if not v:
        return ""
    g = lambda x: f"{x:g}"
    return f"{g(v[0])} {label}" if v[0] == v[-1] else f"{g(v[0])}–{g(v[-1])} {label}"


def headline_attr(inv: Inv) -> Optional[dict]:
    """The number customers ask for first (bedrooms in the real-estate preset): the first PUBLIC number attribute matched as a minimum
    that customers have words for. Never a staff-only one."""
    nums = [a for a in inv.public_attrs() if a.get("type") == "number"]
    return next((a for a in nums if a.get("match") == "min" and a.get("words")), nums[0] if nums else None)


def type_label(l: dict, inv: Inv) -> str:
    return " ".join(listing_types(l, inv)) or inv.noun


def area_of(l: dict) -> str:
    return (str(l.get("location") or "").strip() or str(l.get("city") or "").strip()).title()


def _counted(c: Counter, top: int) -> str:
    items = c.most_common()
    shown = ", ".join(f"{k} ({n})" for k, n in items[:top])
    return shown + (f" and {len(items) - top} other kind{'s' if len(items) - top > 1 else ''}" if len(items) > top else "")


def _features(ls: list[dict], top: int = TOP_FEATURES, share: float = 0.25) -> str:
    """Features at least a quarter of them have, most common first, with how many: "pool (5 of 9)"."""
    c = Counter(f for l in ls for f in {_norm(x) for x in l.get("features") or [] if x})
    keep = [(f, n) for f, n in c.most_common() if n / max(1, len(ls)) >= share][:top]
    return ", ".join(f"{f} ({n} of {len(ls)})" if n < len(ls) else f"{f} (all)" for f, n in keep)


def describe_group(ls: list[dict], inv: Inv, *, with_types: bool = True, with_price: bool = True) -> str:
    """One line about a set of records: count, price range, kinds, headline range, shared features. Never a title or a ref."""
    h = headline_attr(inv)
    priced = [l["price_minor"] for l in ls if l.get("price_minor") is not None]
    per = _period(ls)
    bits = []
    if with_price and priced:
        bits.append(_price_range(priced, inv.currency, per))
    if with_price and len(priced) < len(ls):
        bits.append(f"{len(ls) - len(priced)} price on request")
    if with_types:
        bits.append(_counted(Counter(type_label(l, inv) for l in ls), TOP_TYPES))
    if h:
        r = _num_range([_num((l.get("attributes") or {}).get(h["name"])) for l in ls], (h.get("label") or h["name"]).lower())
        if r:
            bits.append(r)
    f = _features(ls)
    if f:
        bits.append("features: " + f)
    return " · ".join(b for b in bits if b)


def _period(ls: Iterable[dict]) -> str:
    ps = {l.get("price_period") or "" for l in ls if l.get("price_minor") is not None}
    return PER.get(next(iter(ps)), "") if len(ps) == 1 else ""


# ── price bands at the natural gaps ────────────────────────────────────────
def price_bands(ls: list[dict], max_bands: int = 3, min_size: int = 2) -> list[list[dict]]:
    """Split records into up to `max_bands` price bands at the widest gaps in price (on a log scale: ₦70m→₦150m is a bigger jump than
    ₦150m→₦200m). Every band keeps at least `min_size` records. Prices with no clear gap fall back to equal-sized bands. Records without a
    price are left out (described separately)."""
    p = sorted((l for l in ls if l.get("price_minor")), key=lambda l: l["price_minor"])
    n = len(p)
    k = 1 if n < 4 else 2 if n < 6 else max_bands
    if k <= 1:
        return [p] if p else []
    gaps = sorted(((math.log(p[i]["price_minor"] / p[i - 1]["price_minor"]), i) for i in range(min_size, n - min_size + 1)), reverse=True)
    cuts: list[int] = []
    for g, i in gaps:
        if len(cuts) == k - 1 or g < math.log(1.15):           # not a real gap: prices run on continuously
            break
        if all(abs(i - c) >= min_size for c in cuts):
            cuts.append(i)
    if len(cuts) < k - 1:                                       # fill with equal-count cuts, never splitting equal prices
        for j in range(1, k):
            i = round(j * n / k)
            while 0 < i < n and p[i]["price_minor"] == p[i - 1]["price_minor"]:
                i += 1
            if len(cuts) < k - 1 and min_size <= i <= n - min_size and all(abs(i - c) >= min_size for c in cuts):
                cuts.append(i)
    edges = [0, *sorted(cuts), n]
    return [p[a:b] for a, b in zip(edges, edges[1:]) if b > a]


# ── nearest neighbours: drop one requirement at a time ─────────────────────
def _without(req: dict, what: str) -> dict:
    r = {**req, "attrs": dict(req.get("attrs") or {}), "features": list(req.get("features") or []), "must": list(req.get("must") or [])}
    if what == "price":
        r["max_price_minor"] = None
    elif what == "location":
        r["locations"] = []
    elif what == "type":
        r["item_types"], r["type_groups"] = [], []
    elif what == "size":
        r["attrs"] = {}
    elif what == "features":
        r["must"] = [m for m in r["must"] if not str(m).startswith("feature:")]
    return r


def _fits(pool: list[dict], req: dict, inv: Inv) -> list[Match]:
    """Records that meet EVERY requirement left in `req`, judged by the same code as the match list. Exact only: a line says "drop the
    budget and here is what you get", so nothing else may differ (a near miss on top would make that line untrue)."""
    return [m for m in (evaluate(l, req, inv) for l in pool) if m.level == "exact"]


def in_areas(l: dict, locs: list[str]) -> bool:
    lt = _loc_text(l)
    return any(_has_word(lt, x) or _title_places(l, x) for x in locs)


def _place(locs: list[str]) -> str:
    return " or ".join(x.title() for x in locs)


def over_budget(price: int, mx: int) -> str:
    """How far above the budget, the way a person says it: "about 40% above", but "about 34 times" once it is triple or more (the live
    check, Dec 2026, read "about 29900% above the ₦4m budget")."""
    r = price / mx
    return f"about {max(round((r - 1) * 100), 1)}% above" if r < 3 else f"about {round(r)} times"


def _what(req: dict, inv: Inv) -> str:
    return types_phrase(req_groups(req)) if req.get("item_types") else inv.noun


def relaxations(pool: list[dict], req: dict, inv: Inv, *, partial: bool = False) -> list[tuple[float, str]]:
    """(how far it is from what they asked, one line) for each single requirement that, dropped, finds something."""
    out: list[tuple[float, str]] = []
    cur = inv.currency
    locs = req.get("locations") or []
    mx = req.get("max_price_minor")
    what, where = _what(req, inv), f" in {_place(locs)}" if locs else ""
    budget = f" within {short_money(mx, cur)}" if mx else ""
    # 1. the same thing, a higher budget
    if mx:
        ls = [m.listing for m in _fits(pool, _without(req, "price"), inv) if (m.listing.get("price_minor") or 0) > mx]
        if ls:
            low = min(l["price_minor"] for l in ls)
            stretch = low / mx - 1
            out.append((0.5 + stretch, f"{what}{where} at a higher budget: {len(ls)} available, {_price_range([l['price_minor'] for l in ls], cur, _period(ls))}"
                                       f" (the lowest is {over_budget(low, mx)} their budget)"))
    # 2. the same thing within budget, elsewhere (nearby areas first)
    if locs:
        ls = [m.listing for m in _fits(pool, _without(req, "location"), inv) if not in_areas(m.listing, locs)]
        if ls:
            near_first, text = _areas_line(ls, locs, inv)
            sample = " (counted from the most recently updated records only: there are more)" if partial else ""
            # the live-model run (Dec 2026) called Gwagwalada "nearby" Gwarinpa: only the areas marked (nearby) may be called that
            far = "" if near_first else f" (none of these is known to be near {_join_or([l.title() for l in locs])}: don't call them nearby)"
            out.append((1.0 if near_first else 1.6, f"{what}{budget} in other areas{sample}{far}: {text}"))
    # 3. other kinds within budget, in the area
    if req.get("item_types"):
        ls = [m.listing for m in _fits(pool, _without(req, "type"), inv)]
        if ls:
            out.append((1.3, f"other kinds{budget}{where}: {describe_group(ls, inv)}"))
    # 4. smaller / fewer than asked (number attributes), everything else kept
    if req.get("attrs"):
        ls = [m.listing for m in _fits(pool, _without(req, "size"), inv)]
        if ls:
            h = headline_attr(inv)
            label = (h.get("label") or h["name"]).lower() if h else "size"
            out.append((1.2, f"{what}{where}{budget} without the {label} requirement: {describe_group(ls, inv, with_types=False)}"))
    # 5. without the must-have features
    if any(str(m).startswith("feature:") for m in req.get("must") or []):
        ls = [m.listing for m in _fits(pool, _without(req, "features"), inv)]
        if ls:
            out.append((1.4, f"{what}{where}{budget} without the must-have features: {describe_group(ls, inv, with_types=False)}"))
    # 6. nothing with ONE change: the same kind in other areas at a higher budget (two changes, so only when nothing nearer exists)
    if not out and locs and mx:
        ls = [m.listing for m in _fits(pool, _without(_without(req, "price"), "location"), inv) if not in_areas(m.listing, locs)]
        if ls:
            _, text = _areas_line(ls, locs, inv)
            out.append((2.5, f"{what} in other areas, at a higher budget: {text}"))
    return sorted(out, key=lambda x: x[0])


def _join_or(xs: list[str]) -> str:
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " or " + xs[-1]


def _areas_line(ls: list[dict], locs: list[str], inv: Inv) -> tuple[bool, str]:
    """'Gwagwalada (nearby): 1, from ₦40m; Lugbe: 2, from ₦30m and 3 other areas' — areas next to the ones asked for first. (nearby first?, text)"""
    near = {n for x in locs for n in inv.nearby.get(x, [])} | {n for x in locs for n in inv.around.get(x, [])}
    by_area: dict[str, list[dict]] = {}
    for l in ls:
        by_area.setdefault(area_of(l) or "area not stated", []).append(l)
    is_near = lambda a: any(_has_word(_norm(a), n) for n in near)
    order = sorted(by_area.items(), key=lambda kv: (not is_near(kv[0]), -len(kv[1]), min(x.get("price_minor") or 0 for x in kv[1])))
    def part(a: str, v: list[dict]) -> str:
        prices = [x["price_minor"] for x in v if x.get("price_minor")]
        return f"{a}{' (nearby)' if is_near(a) else ''}: {len(v)}" + (f", from {short_money(min(prices), inv.currency)}" if prices else "")
    more = f" and {len(order) - TOP_AREAS} other areas" if len(order) > TOP_AREAS else ""
    return is_near(order[0][0]), "; ".join(part(a, v) for a, v in order[:TOP_AREAS]) + more


def area_overview(pool: list[dict], req: dict, inv: Inv) -> list[str]:
    """Everything available in the areas they asked for (any type, any price, same category), in price bands."""
    locs = req.get("locations") or []
    if not locs:
        return []
    ls = [l for l in pool if in_areas(l, locs)]
    place = _place(locs)
    if not ls:                                    # nothing in the area itself: the picture of the areas around it, said as such
        near = list(dict.fromkeys(n for x in locs for n in [*inv.nearby.get(x, []), *inv.around.get(x, [])]))
        ls = [l for l in pool if in_areas(l, near)] if near else []
        if not ls:
            return []
        areas = sorted({area_of(l) for l in ls if area_of(l)})
        place = f"the areas around {place} ({', '.join(areas[:TOP_AREAS])}{' and others' if len(areas) > TOP_AREAS else ''})"
    out = []
    for key, group in _by_market(ls):
        label = f" {key}" if key else ""
        priced = [l["price_minor"] for l in group if l.get("price_minor")]
        head = f"everything available{label} in {place}: {len(group)}" + (f", {_price_range(priced, inv.currency, _period(group))}" if priced else "")
        bands = price_bands(group)
        if len(bands) <= 1:
            out.append(f"{head} · {describe_group(group, inv, with_price=False)}")
        else:
            out.append(head + ", by budget:")
            out += [f"   – {describe_group(b, inv)}" for b in bands]
        no_price = [l for l in group if not l.get("price_minor")]
        if no_price and bands:
            out.append(f"   – price on request: {describe_group(no_price, inv, with_price=False)}")
    return out


def _by_market(ls: list[dict]) -> list[tuple[str, list[dict]]]:
    """Records whose prices can be compared: same category and same price period (a yearly rent is never in a range with a sale price)."""
    groups: dict[tuple, list[dict]] = {}
    for l in ls:
        groups.setdefault((l.get("category") or "", l.get("price_period") or ""), []).append(l)
    many = len(groups) > 1
    out = []
    for (cat, per), g in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:2]:
        out.append((f"for {cat}{(' (' + per + 'ly)') if per in ('month', 'year', 'week') else ''}" if many and cat else "", g))
    return out


# ── the closest REAL options when nothing fits ─────────────────────────────
CLOSEST_SHOWN = 3


def distance(l: dict, req: dict, inv: Inv) -> Optional[tuple[float, list[str]]]:
    """How far one record is from what they asked for, and what is different, in the customer's terms. None when it is no alternative at
    all: another category (a renter is never offered a sale), another family (a plot is no stand-in for a house), a type they ruled out.
    Everything else is a matter of degree: being over budget weighs most, then the area, then the kind and the size."""
    if l.get("status", "available") != "available":
        return None
    cat = req.get("category")
    if cat and l.get("category") and l["category"] != cat:
        return None
    have_l = listing_types(l, inv)
    have = set(have_l)
    if have and any(set(e) <= have for e in req_groups(req, "excluded_types", "excluded_groups")):
        return None
    d, diffs, cur = 0.0, [], inv.currency
    if cat and not l.get("category"):
        d += 0.3; diffs.append(f"its listing doesn't say whether it's for {cat}")
    want = req_groups(req)
    if want and not any(set(g) <= have for g in want):
        wf = {inv.family_of[t] for g in want for t in g if t in inv.family_of}
        hf = {inv.family_of[t] for t in have if t in inv.family_of}
        if wf and hf and not (wf & hf):
            return None
        d += 0.6
        diffs.append(f"a {' '.join(have_l)}, not a {types_phrase(want)}" if have else f"its listing doesn't say whether it's a {types_phrase(want)}")
    mx, price = req.get("max_price_minor"), l.get("price_minor")
    if mx:
        if price is None:
            d += 0.8; diffs.append("price on request")
        elif price > mx:
            over = price / mx - 1
            d += 2.0 * min(over, 5.0) + math.log1p(max(0.0, over - 5.0))      # past the cap, the cheaper one is still nearer
            diffs.append(f"{short_money(price, cur)}{PER.get(l.get('price_period') or '', '')}, {over_budget(price, mx)} the {short_money(mx, cur)} budget")
        else:
            d += 0.3 * (1 - price / mx)                     # within budget: the one that uses it best first
    locs = req.get("locations") or []
    if locs and not in_areas(l, locs):
        lt = _loc_text(l)
        near = next((x for x in locs for n in inv.nearby.get(x, []) if _has_word(lt, n)), None)
        d += 0.5 if near else 1.2
        diffs.append(f"in {area_of(l)}, next to {near.title()}" if near else f"in {area_of(l) or 'another area'}, not {_place(locs)}")
    attrs = l.get("attributes") or {}
    for name, cond in (req.get("attrs") or {}).items():
        a = inv.attr(name) or {"name": name, "type": "text"}
        label = (a.get("label") or name).lower()
        if a.get("type") == "number":
            want_n, got = float(cond["value"]), _num(attrs.get(name))
            if got is None:
                d += 0.3; diffs.append(f"{label} not on file"); continue
            short = (want_n - got) if a.get("match", "exact") == "min" else (got - want_n) if a.get("match") == "max" else abs(got - want_n)
            if short > 0:
                d += 0.5 * short; diffs.append(f"{got:g} {label}, not {want_n:g}")
        elif cond.get("value") in (True, None) and not _truthy(attrs.get(name)):
            d += 0.3; diffs.append(f"no {label} on file")
    lf = {_norm(f) for f in (l.get("features") or [])}
    for f in req.get("features") or []:
        if f"feature:{f}" in (req.get("must") or []) and not (f in lf or any(_norm(w) in lf for w in inv.features.get(f, []))):
            d += 0.4; diffs.append(f"no {f} on file")
    return d, diffs


def closest_options(pool: Iterable[dict], req: dict, inv: Inv, *, rejected: Optional[set] = None, k: int = CLOSEST_SHOWN,
                    known: Optional[list[Match]] = None) -> list[Match]:
    """The few REAL records nearest to what they asked for, nearest first, each with what is different. This is what a good agent does when
    they don't have the thing: "we don't have that, but let me walk you through the closest we have", naming real options, instead of a
    vague picture or an offer to "check surrounding areas" (demo review, Dec 2026). Never two near-copies (same type, area and price)."""
    rated = {m.listing.get("id"): m for m in known or []}       # the matcher's own wording for options it already rated close
    seen, scored = set(), []
    for l in [*(m.listing for m in known or []), *pool]:
        if l.get("id") in seen or l.get("id") in (rejected or set()):
            continue
        seen.add(l.get("id"))
        r = distance(l, req, inv)
        if r is not None:
            scored.append((r[0], r[1], l))
    scored.sort(key=lambda x: (x[0], -quality(x[2])))
    out: list[Match] = []
    for d, diffs, l in scored:
        if len(out) >= k:
            break
        if any(_similar(l, m.listing, inv) >= 1.0 for m in out):
            continue
        prior = rated.get(l.get("id"))
        out.append(Match(l, "close", diffs=list(prior.diffs) if prior and prior.diffs else diffs, score=-d,
                         has_nice=list(prior.has_nice) if prior else [], missing_nice=list(prior.missing_nice) if prior else []))
    return out


def lowest_price_line(pool: Iterable[dict], req: dict, inv: Inv) -> Optional[str]:
    """When the budget is below everything of the kind they want: the honest floor, so they hear the real number instead of a vague "a bit
    more". Only records that are otherwise an alternative (same category and family) count."""
    mx = req.get("max_price_minor")
    if not mx:
        return None
    ok = [l for l in pool if l.get("price_minor") is not None and distance(l, {**req, "max_price_minor": None}, inv) is not None]
    if not ok:
        return None
    low = min(ok, key=lambda l: l["price_minor"])
    if low["price_minor"] <= mx:
        return None
    want = req_groups(req)
    typed = [l for l in ok if not want or any(set(g) <= set(listing_types(l, inv)) for g in want)]
    cat = {"rent": " for rent", "sale": " for sale", "shortlet": " as a shortlet"}.get(req.get("category") or "", "")
    anywhere = " (in any area: another area won't be cheaper)" if req.get("locations") else ""
    tail = " Say that number plainly; never imply something cheaper exists or offer to look elsewhere."
    if typed:
        t = min(typed, key=lambda l: l["price_minor"])
        line = (f"BUDGET BELOW EVERYTHING: the lowest-priced {_what(req, inv)}{cat} we have{anywhere} is {short_money(t['price_minor'], inv.currency)}"
                f"{PER.get(t.get('price_period') or '', '')} ({t.get('title')}).")
        if low is not t:
            line += (f" The lowest-priced {inv.noun}{cat} of any kind is {short_money(low['price_minor'], inv.currency)}"
                     f"{PER.get(low.get('price_period') or '', '')} ({low.get('title')}).")
        return line + tail
    return (f"BUDGET BELOW EVERYTHING: we have no {_what(req, inv)}{cat} at all. The lowest-priced {inv.noun}{cat} we have{anywhere} is "
            f"{short_money(low['price_minor'], inv.currency)}{PER.get(low.get('price_period') or '', '')} ({low.get('title')}, a "
            f"{' '.join(listing_types(low, inv)) or inv.noun})." + tail)


def inventory_at_a_glance(pool: Iterable[dict], inv: Inv) -> str:
    """What the agency has, by category and kind, in one short phrase: "for sale: duplex (3), flat (1); for rent: flat (2)"."""
    by_cat: dict[str, Counter] = {}
    for l in pool:
        if l.get("status", "available") != "available":
            continue
        kind = " ".join(listing_types(l, inv)) or inv.noun
        by_cat.setdefault(l.get("category") or "", Counter())[kind] += 1
    parts = []
    for cat, c in sorted(by_cat.items(), key=lambda x: -sum(x[1].values())):
        label = {"rent": "for rent", "sale": "for sale", "shortlet": "shortlet"}.get(cat, f"for {cat}" if cat else "")
        parts.append((f"{label}: " if label else "") + _counted(c, TOP_TYPES))
    return "; ".join(parts)


TAKEOVER = ("HOW TO ANSWER — take charge, like an experienced agent: 1) one short, plain line that we don't have exactly that (never a long apology). "
            "2) Lead straight into the closest real options: \"let me walk you through the closest we have\" and name two or three of the CLOSEST WE HAVE "
            "above by title, each with its price and the one thing that's different. Use the general picture only to add context. "
            "3) End with ONE question: which one is worth a closer look, or which way they'd bend (budget, area or size). "
            "NEVER offer to search, look around, check other or surrounding areas, find something \"near you\", keep an eye out, or forward the "
            "request: these records ARE everything we have, and you have just looked. Don't promise to check anything.")


def no_match_block(pool: list[dict], req: dict, inv: Inv, *, rejected: Optional[set] = None, describe: Callable[[dict, Inv], str],
                   partial: bool = False) -> list[str]:
    """The lines the assistant gets when nothing (or nothing exact) fits: what IS there, as a general picture."""
    pool = [l for l in pool if l.get("id") not in (rejected or set()) and l.get("status", "available") == "available"]
    cats = {l.get("category") for l in pool}
    if req.get("category") is None and len(cats) > 1:
        pool_for = lambda c: [l for l in pool if l.get("category") == c]
        top = [c for c, _ in Counter(l.get("category") for l in pool).most_common(2)]
        rel = [(d, f"[for {c}] {t}") for c in top for d, t in relaxations(pool_for(c), req, inv, partial=partial)]
        rel.sort(key=lambda x: x[0])
    else:
        rel = relaxations(pool, req, inv, partial=partial)
    area = area_overview(pool, req, inv)
    lines = [f"• {t}" for _, t in rel][: MAX_LINES - min(len(area), 4)] + [f"• {a}" if not a.startswith("   ") else a for a in area]
    lines = lines[:MAX_LINES + 3]
    if not lines:
        return []
    return ["THE GENERAL PICTURE — computed from the live records, for context: quote only these numbers, and call an area nearby only if it is "
            "marked (nearby) here:", *lines]


# ── variety when many fit ──────────────────────────────────────────────────
def _similar(a: dict, b: dict, inv: Inv) -> float:
    s = 0.0
    if set(listing_types(a, inv)) == set(listing_types(b, inv)):
        s += 0.4
    if area_of(a) and area_of(a) == area_of(b):
        s += 0.3
    pa, pb = a.get("price_minor"), b.get("price_minor")
    if pa and pb and abs(pa - pb) <= 0.1 * max(pa, pb):
        s += 0.3
    return s


def pick_varied(ranked: list[Match], k: int, inv: Inv, *, weight: float = 1.0) -> list[Match]:
    """The k to show out of many: maximal marginal relevance. The best one always comes first; each next one is the most relevant that is
    NOT a near copy of one already picked (same type, same area, price within 10%). Returned in their original (relevance) order."""
    if len(ranked) <= k:
        return list(ranked)
    n = len(ranked)
    rel = {i: 1 - 0.5 * i / n for i in range(n)}       # they all fit; rank decides between equals, it shouldn't drown out variety
    chosen = [0]
    while len(chosen) < k:
        best = max((i for i in range(n) if i not in chosen),
                   key=lambda i: rel[i] - weight * max(_similar(ranked[i].listing, ranked[j].listing, inv) for j in chosen))
        chosen.append(best)
    return [ranked[i] for i in sorted(chosen)]


def many_summary(exact: list[Match], inv: Inv, *, partial: bool = False) -> Optional[str]:
    if len(exact) < MANY_EXACT:
        return None
    ls = [m.listing for m in exact]
    areas = Counter(area_of(l) for l in ls if area_of(l))
    where = f" · areas: {_counted(areas, TOP_AREAS).replace(' other kinds', ' other areas').replace(' other kind', ' other area')}" if len(areas) > 1 else ""
    head = f"AT LEAST {len(exact)} EXACT MATCHES (more exist than were read; never quote a total)" if partial else f"ALL {len(exact)} EXACT MATCHES"
    total = "Plenty" if partial else f"{len(exact)}"
    return (f"{head} AT A GLANCE: {describe_group(ls, inv)}{where}. HOW TO ANSWER: that is too many to read out, so open with this picture in one "
            f"line (\"{total} fit, from ... to ..., mostly ...\"), then either name two or three of the few below (picked to be different from "
            "each other) or ask ONE question that narrows it most (size, budget, area or a must-have feature). Never reply with only a question: "
            "they should learn what is available in the same message. Don't list them all.")
