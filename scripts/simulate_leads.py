"""Mock simulation: many customers asking one agency for different properties at the same time, through the REAL message pipeline.

In memory only: an in-memory database, a recording fake WhatsApp, and a stand-in for the AI model. Nothing is sent anywhere and no
production data, key or service is touched. The agency and every listing are invented ("Capital Homes Abuja", fictional estates).

What the code decides is checked here; the wording of each reply is the AI model's and is NOT produced in this run (the stand-in model
returns a placeholder). Per customer message:

  * understanding  - did the code pick up the area, kind, budget and bedrooms the customer gave? (compared with what the generator meant)
  * honesty        - is the number of exact matches the assistant is given the same as an independent brute-force search of the stock?
  * guidance       - when nothing fits: are the closest REAL options named (2-3, in the market they asked for), with a general picture
                     (same area at a higher budget, the same within budget elsewhere, ...) that names no listing itself?
  * plenty         - with many matches: a one-line summary and a few varied ones, not a wall of listings
  * size           - the search block stays bounded whether an area has 8 or 150 listings
  * speed          - time per message with many customers at once. Our code only: the database and the model are in memory here, so in
                     production add the AI model's time (usually 1-4 s) and the database round trips.

    python -m scripts.simulate_leads                                  # 300 customers, 40 at a time (the server's default)
    python -m scripts.simulate_leads --customers 1000 --concurrency 200 --samples 10 --out sim.md
    python -m scripts.simulate_leads --live-model --max-messages 30 --out live.md     # REAL AI model: see below

--live-model sends each turn's prompt to the REAL AI model with the keys in .env (the same providers, order and hedging as production), so
the replies' wording can be read and checked. It costs a little per message, so it needs --max-messages (at most 60). Everything else
stays in memory: the database is the in-memory one, WhatsApp is the recording fake, nothing is stored or sent, and the .env's database
settings are never used. Only invented customers and listings go to the model.
"""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import copy
import math
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

from hooze.capabilities import listings as L
from hooze.capabilities.listings import ListingsCapability, forget_vocab
from hooze.runtime.models import Action, Interpretation
from tests.conftest import make_world
from tests.portal_world import lagos_config

PHONE: contextvars.ContextVar[str] = contextvars.ContextVar("phone", default="")

# ── the agency's stock ──────────────────────────────────────────────────────────
# area: (tier, number of listings). Gwarinpa is deliberately large (150) and Dawaki tiny (8): the search has to behave in both.
AREAS = {"Maitama": ("prime", 45), "Asokoro": ("prime", 30), "Guzape": ("prime", 20), "Katampe": ("upper", 20), "Wuse 2": ("upper", 40),
         "Jabi": ("upper", 30), "Jahi": ("upper", 20), "Life Camp": ("upper", 25), "Gwarinpa": ("mid", 150), "Lokogoma": ("mid", 30),
         "Apo": ("mid", 20), "Utako": ("mid", 15), "Kubwa": ("outer", 50), "Lugbe": ("outer", 40), "Kuje": ("outer", 25),
         "Gwagwalada": ("outer", 12), "Karu": ("outer", 15), "Dawaki": ("outer", 8)}
CODE = {"Maitama": "MAI", "Asokoro": "ASO", "Guzape": "GUZ", "Katampe": "KAT", "Wuse 2": "WU2", "Jabi": "JAB", "Jahi": "JAH", "Life Camp": "LFC",
        "Gwarinpa": "GWR", "Lokogoma": "LOK", "Apo": "APO", "Utako": "UTK", "Kubwa": "KUB", "Lugbe": "LUG", "Kuje": "KUJ", "Gwagwalada": "GWG",
        "Karu": "KAR", "Dawaki": "DAW"}
NEARBY = {"kuje": ["gwagwalada", "kuchiyako"], "gwagwalada": ["kuje"], "lugbe": ["airport road", "apo"], "kubwa": ["dawaki", "gwarinpa", "bwari"],
          "dawaki": ["kubwa", "gwarinpa"], "lokogoma": ["apo", "galadimawa", "gudu"], "apo": ["lokogoma", "guzape", "gudu"], "karu": ["nyanya", "jikwoyi"],
          "life camp": ["jabi", "gwarinpa", "kado"], "jahi": ["katampe", "gwarinpa", "kado"], "utako": ["jabi", "wuse 2"]}
NOT_COVERED_KNOWN = ["Bwari", "Kado", "Galadimawa", "Nyanya"]       # in the nearby map, so understood, but the agency has nothing there
UNKNOWN_AREAS = ["Mpape", "Idu", "Wuye", "Dei-Dei"]                  # never mentioned anywhere: the code can't know they are places

# kind -> (item_type, title word, the types the record really is)
KINDS = {"land": ("land", "Plot", {"land"}), "flat": ("flat", "Flat", {"flat"}), "mini-flat": ("mini-flat", "Mini Flat", {"mini-flat"}),
         "studio": ("studio", "Self Contain", {"studio"}), "terrace": ("terrace", "Terrace Duplex", {"terrace", "duplex"}),
         "semi": ("semi-detached", "Semi-Detached Duplex", {"semi-detached", "duplex"}), "detached": ("detached", "Detached Duplex", {"detached", "duplex"}),
         "bungalow": ("bungalow", "Bungalow", {"bungalow"}), "penthouse": ("penthouse", "Penthouse", {"penthouse"}),
         "shop": ("shop", "Shop", {"shop"}), "office": ("office", "Office Space", {"office"})}
SALE_M = {"prime": {"detached": (450, 1500), "semi": (300, 700), "terrace": (250, 450), "flat": (150, 400), "penthouse": (500, 1200), "land": (200, 800)},
          "upper": {"detached": (220, 600), "semi": (160, 350), "terrace": (130, 260), "flat": (80, 200), "land": (80, 300)},
          "mid": {"detached": (150, 400), "semi": (110, 250), "terrace": (90, 180), "flat": (45, 130), "bungalow": (60, 120), "land": (35, 150)},
          "outer": {"detached": (120, 300), "semi": (90, 220), "terrace": (70, 160), "bungalow": (30, 90), "flat": (25, 70), "land": (8, 100)}}
RENT_M = {"prime": {"detached": (20, 60), "semi": (15, 35), "terrace": (12, 25), "flat": (8, 25), "penthouse": (25, 50)},
          "upper": {"detached": (10, 25), "semi": (8, 18), "terrace": (6, 14), "flat": (4, 10), "mini-flat": (2, 4), "office": (5, 20), "shop": (2, 8)},
          "mid": {"detached": (6, 15), "semi": (5, 10), "terrace": (4, 8), "flat": (2.5, 6), "mini-flat": (1.2, 2.5), "studio": (0.8, 1.5), "office": (3, 10), "shop": (1, 4)},
          "outer": {"detached": (3, 8), "semi": (2.5, 6), "bungalow": (1.2, 3), "flat": (0.8, 2.5), "mini-flat": (0.5, 1.2), "studio": (0.3, 0.8), "shop": (0.5, 2)}}
SALE_W = {"prime": {"detached": 35, "semi": 20, "terrace": 15, "flat": 15, "penthouse": 5, "land": 10},
          "upper": {"detached": 20, "semi": 20, "terrace": 20, "flat": 25, "land": 15},
          "mid": {"detached": 15, "semi": 20, "terrace": 20, "flat": 25, "bungalow": 5, "land": 15},
          "outer": {"detached": 10, "semi": 15, "terrace": 15, "bungalow": 15, "flat": 15, "land": 30}}
RENT_W = {"prime": {"detached": 25, "semi": 20, "terrace": 15, "flat": 35, "penthouse": 5},
          "upper": {"detached": 10, "semi": 15, "terrace": 15, "flat": 40, "mini-flat": 10, "office": 6, "shop": 4},
          "mid": {"detached": 8, "semi": 12, "terrace": 15, "flat": 35, "mini-flat": 12, "studio": 8, "office": 5, "shop": 5},
          "outer": {"detached": 5, "semi": 10, "bungalow": 15, "flat": 30, "mini-flat": 20, "studio": 15, "shop": 5}}
BEDS = {"detached": (4, 6), "semi": (3, 5), "terrace": (3, 5), "flat": (1, 4), "penthouse": (3, 4), "bungalow": (2, 4), "mini-flat": (1, 1), "studio": (1, 1)}
FEATURE_P = {"prime": {"pool": .5, "gym": .3, "bq": .7, "security": .9, "power": .6}, "upper": {"pool": .2, "gym": .15, "bq": .5, "security": .8, "power": .5},
             "mid": {"pool": .08, "gym": .05, "bq": .35, "security": .7, "power": .4}, "outer": {"pool": .03, "gym": .02, "bq": .25, "security": .5, "power": .3}}
OVERRIDE = {("Kuje", "land"): (70, 120), ("Kuje", "flat"): (55, 90)}      # Kuje as in the agency's example: nothing for ₦50m, houses ₦90m–₦300m
SUFFIX = ["", " Phase 2", " Extension", " Estate", " Gardens", " Hills", " Close", " Court"]


def _pick(rnd: random.Random, weights: dict) -> str:
    return rnd.choices(list(weights), weights=list(weights.values()))[0]


def _nice(n: float) -> int:
    """A price an agent would list: ₦1m steps above ₦20m, ₦5m above ₦200m, ₦100k steps for rents, ₦5k for nightly."""
    step = 5_000_000 if n >= 200_000_000 else 1_000_000 if n >= 20_000_000 else 100_000 if n >= 1_000_000 else 50_000 if n >= 100_000 else 5_000
    return max(step, int(round(n / step) * step))


def make_stock(rnd: random.Random, scale: float = 1.0) -> list[dict]:
    out, n = [], Counter()
    for area, (tier, count) in AREAS.items():
        for _ in range(max(3, round(count * scale))):
            r = rnd.random()
            if r < 0.6:
                cat, kind = "sale", _pick(rnd, SALE_W[tier]); lo, hi = OVERRIDE.get((area, kind), SALE_M[tier][kind]); price, period = rnd.uniform(lo, hi) * 1e6, None
            elif r < 0.95 or tier == "outer":
                cat, kind = "rent", _pick(rnd, RENT_W[tier]); lo, hi = RENT_M[tier][kind]; price, period = rnd.uniform(lo, hi) * 1e6, "year"
            else:
                cat, kind, price, period = "shortlet", "flat", rnd.uniform(60, 250) * 1e3, "night"
            item_type, word, _ = KINDS[kind]
            beds = rnd.randint(*BEDS[kind]) if kind in BEDS else None
            attrs: dict = {"bedrooms": beds}
            if kind == "land":
                attrs["size_sqm"] = rnd.choice([300, 450, 500, 600, 800, 1000, 1500, 2000])
                title = f"{attrs['size_sqm']}sqm {word}, {area}{rnd.choice(SUFFIX)}"
            elif beds and kind not in ("mini-flat", "studio"):
                title = f"{beds}-Bed {word}, {area}{rnd.choice(SUFFIX)}"
            else:
                title = f"{word}, {area}{rnd.choice(SUFFIX)}"
            feats = [] if kind in ("land", "shop", "office") else [f for f, p in FEATURE_P[tier].items() if rnd.random() < p]
            n[area] += 1
            out.append({"ref": f"{CODE[area]}-{n[area]:03d}", "title": title, "category": cat, "item_type": item_type, "price_minor": _nice(price) * 100,
                        "price_period": period, "location": area, "city": "Abuja", "features": feats, "attributes": attrs,
                        "status": rnd.choices(["available", "sold", "reserved", "rented"], weights=[94, 2, 2, 2])[0],
                        "description": f"{title}. Good access road, {('gated, ' if 'security' in feats else '')}close to shops.",
                        "media": [{"type": "image", "url": f"https://cdn.example/{CODE[area].lower()}-{n[area]:03d}-1.jpg"}] if rnd.random() < 0.85 else [],
                        "_kind": kind})
    return out


# ── what customers ask ──────────────────────────────────────────────────────────
# kind -> the ways customers say it, each with what it means ("terrace" alone is a terrace; "terrace duplex" is both)
ASK_KIND = {"land": [("land", {"land"}), ("a plot", {"land"}), ("plot of land", {"land"})], "flat": [("flat", {"flat"}), ("apartment", {"flat"})],
            "mini-flat": [("mini flat", {"mini-flat"})], "studio": [("self contain", {"studio"}), ("selfcon", {"studio"})],
            "terrace": [("terrace duplex", {"terrace", "duplex"}), ("terrace", {"terrace"})],
            "semi": [("semi-detached duplex", {"semi-detached", "duplex"}), ("semi detached duplex", {"semi-detached", "duplex"})],
            "detached": [("fully detached duplex", {"detached", "duplex"}), ("detached duplex", {"detached", "duplex"})],
            "duplex": [("duplex", {"duplex"})], "bungalow": [("bungalow", {"bungalow"})], "penthouse": [("penthouse", {"penthouse"})],
            "shop": [("shop", {"shop"})], "office": [("office space", {"office"})]}
HOUSES = {"terrace", "semi", "detached"}


@dataclass
class Want:
    category: Optional[str] = None
    kind: Optional[str] = None
    types: Optional[set] = None                      # what the words they used mean
    phrase: Optional[str] = None                     # the words they used
    area: Optional[str] = None
    budget: Optional[int] = None                     # naira
    beds: Optional[int] = None
    must: Optional[str] = None                       # a must-have feature

    def copy(self, **kw) -> "Want":
        d = dict(self.__dict__); d.update(kw)
        return Want(**d)


@dataclass
class Step:
    text: str
    want: Want                                       # everything the customer has asked for so far, as the generator means it
    stated: set                                      # the fields THIS message states (only those are checked for understanding)
    intent: Optional[str] = None                     # what the stand-in model does: share the first option / ask to book
    # filled in by the run
    block: str = ""
    req: dict = field(default_factory=dict)
    outcome: str = ""
    seconds: float = 0.0
    # --live-model only
    sent: list = field(default_factory=list)          # what actually went to the customer (after the guard), in order
    media: int = 0                                    # photos/videos sent
    actions: list = field(default_factory=list)       # what the model asked for
    provider: str = ""
    model_s: float = 0.0
    degraded: bool = False


@dataclass
class Customer:
    phone: str
    name: str
    scenario: str
    steps: list[Step]


def money(n: int, rnd: random.Random, rent: bool = False) -> str:
    if n >= 1_000_000_000:
        forms = [f"{n / 1e9:g}bn", f"{n / 1e9:g} billion", f"₦{n / 1e9:g}bn"]
    elif n >= 1_000_000:
        forms = [f"{n / 1e6:g} million", f"{n / 1e6:g}m", f"₦{n:,}", f"N{n / 1e6:g}m", f"{n:,} naira"]
    else:
        forms = [f"{n / 1e3:g}k", f"₦{n:,}", f"{n:,} naira"]
    s = rnd.choice(forms)
    return s + (rnd.choice(["", " yearly", " per year", " a year"]) if rent else "")


def say_kind(rnd: random.Random, kind: str) -> tuple[str, set]:
    return rnd.choice(ASK_KIND[kind])


def want(rnd: random.Random, kind: str, **kw) -> "Want":
    phrase, types = say_kind(rnd, kind)
    return Want(kind=kind, phrase=phrase, types=types, **kw)


def _round_budget(n: float) -> int:
    for step in (50_000_000, 10_000_000, 5_000_000, 1_000_000, 500_000, 100_000, 50_000):
        if n >= step * 4:
            return int(math.ceil(n / step) * step)
    return int(math.ceil(n / 10_000) * 10_000)


def opening(rnd: random.Random, w: Want, area_text: Optional[str] = None) -> str:
    """One natural first message (several registers, some lowercase/pidgin), stating exactly the fields set in `w`."""
    area = area_text or w.area
    kind = w.phrase
    rent = w.category == "rent"
    beds = f"{w.beds} bedroom " if w.beds else ""
    bud = money(w.budget, rnd, rent) if w.budget else None
    buy = {"sale": rnd.choice(["buy", "purchase"]), "rent": "rent", "shortlet": "short let", None: None}[w.category]
    must = f" It must have a {('swimming pool' if w.must == 'pool' else w.must)}." if w.must else ""
    what = f"{beds}{kind}" if kind else (f"{beds}house" if beds else "property")
    forms = []
    if buy and area and bud:
        forms += [f"Good evening. I'm looking to {buy} {what} in {area}, my budget is {bud}.{must}",
                  f"Hello, I want to {buy} {what} in {area} for {bud}.{must}",
                  f"pls i need {what} to {buy} in {area.lower()}, not more than {bud}.{must}",
                  f"Good afternoon sir, I dey find {what} to {buy} for {area}, my budget na {bud}.{must}",
                  f"Hi! Looking to {buy} {what} around {area}, budget {bud}.{must}"]
    elif buy and area:
        forms += [f"Hello, I want to {buy} {what} in {area}.{must}", f"Good morning, do you have {what} to {buy} in {area}?{must}"]
    elif area and bud:
        forms += [f"Do you have any {what} in {area} for {bud}?", f"{what} in {area}, {bud}. What do you have?"]
    elif buy and bud:
        forms += [f"I want to {buy} {what}, my budget is {bud}.", f"Hello, looking to {buy} {what}, about {bud}."]
    elif area:
        forms += [f"What do you have in {area}?", f"Hi, I'm interested in {area}."]
    elif buy:
        forms += [f"Hello, I want to {buy} a {kind or 'house'}.", f"Good day, I'm looking to {buy}."]
    else:
        forms += ["Hi", "Good morning", "Hello, I saw your page on Instagram"]
    return rnd.choice(forms)


def oracle(stock: list[dict], w: Want, *, drop: str = "") -> list[dict]:
    """Independent brute-force search (not the code under test): what EXACTLY fits `w` in the generator's own terms."""
    out = []
    for l in stock:
        if l["status"] != "available":
            continue
        if w.category and l["category"] != w.category:
            continue
        if w.budget and drop != "price" and l["price_minor"] > w.budget * 100:
            continue
        if w.area and drop != "location" and l["location"].lower() != w.area.lower():
            continue
        if w.types and drop != "type" and not w.types <= KINDS[l["_kind"]][2]:
            continue
        if w.beds and drop != "size" and not ((l["attributes"].get("bedrooms") or 0) >= w.beds):
            continue
        if w.must and drop != "features" and w.must not in l["features"]:
            continue
        out.append(l)
    return out


def make_customers(rnd: random.Random, stock: list[dict], n: int) -> list[Customer]:
    avail = [l for l in stock if l["status"] == "available"]
    by = defaultdict(list)                                            # (category, area, kind) -> listings
    for l in avail:
        by[(l["category"], l["location"], l["_kind"])].append(l)
    custs: list[Customer] = []
    scen = {"fits": 28, "under_budget": 24, "kind_not_in_area": 10, "too_many_beds": 5, "area_not_covered": 5, "area_unknown": 4, "vague": 10,
            "many": 9, "question_form": 5}
    for i in range(n):
        phone, name = f"23480{70000000 + i:08d}", rnd.choice(["Chidi", "Amaka", "Tunde", "Halima", "Emeka", "Zainab", "Bola", "Musa", "Ngozi", "Yusuf", "Aisha", "Femi"])
        s = "under_budget" if i == 0 else _pick(rnd, scen)            # customer 0 is the land-in-Kuje-for-₦50m case, always
        steps: list[Step] = []
        if i == 0:
            w = Want(category="sale", kind="land", phrase="land", types={"land"}, area="Kuje", budget=50_000_000)
            steps.append(Step("Good evening. I'm looking for land in Kuje for 50 million", w, {"kind", "area", "budget"}))      # buy/rent not said
            cheapest = min(l["price_minor"] for l in by[("sale", "Kuje", "land")]) // 100
            steps.append(Step(f"Ok. I can stretch to {money(_round_budget(cheapest), rnd)}", w.copy(budget=_round_budget(cheapest)), {"budget"}))
            custs.append(Customer(phone, "Chinedu", "under_budget", steps)); continue
        if s in ("fits", "question_form"):
            l = rnd.choice([x for x in avail if x["category"] in ("sale", "rent")])
            kind = l["_kind"]
            want_kind = "duplex" if kind in HOUSES and rnd.random() < 0.3 else kind
            beds = l["attributes"].get("bedrooms") if l["attributes"].get("bedrooms") and rnd.random() < 0.6 else None
            w = want(rnd, want_kind, category=l["category"], area=l["location"], budget=_round_budget(l["price_minor"] / 100 * rnd.uniform(1.0, 1.35)), beds=beds)
            if s == "question_form":
                text = rnd.choice([f"Do you have a {beds or ''}{' bedroom ' if beds else ''}{w.phrase} for {w.category} in {w.area}? My budget is {money(w.budget, rnd, w.category == 'rent')}",
                                   f"Is there any {w.phrase} for {w.category} in {w.area} under {money(w.budget, rnd)}?"]).replace("  ", " ")
                if "bedroom" not in text:
                    w = w.copy(beds=None)
                steps.append(Step(text, w, {"category", "kind", "area", "budget"} | ({"beds"} if w.beds else set())))
            else:
                steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget"} | ({"beds"} if beds else set())))
            r = rnd.random()
            if r < 0.5:
                steps.append(Step("Please send me pictures of the first one", w, set(), intent="share"))
                if rnd.random() < 0.6:
                    steps.append(Step("Nice. Can I come and see it on Saturday by 11am?", w, set(), intent="book"))
            elif r < 0.75 and (w.beds or 0) < 5 and kind in BEDS:
                nb = (w.beds or l["attributes"].get("bedrooms") or 2) + 1
                steps.append(Step(f"Actually I need at least {nb} bedrooms", w.copy(beds=nb), {"beds"}))
        elif s == "under_budget":
            keys = [k for k, v in by.items() if k[0] in ("sale", "rent") and k[2] not in ("shop", "office") and len(v) >= 1]
            cat, area, kind = rnd.choice(keys)
            cheapest = min(x["price_minor"] for x in by[(cat, area, kind)]) // 100
            budget = _round_budget(cheapest * rnd.uniform(0.3, 0.7))
            w = want(rnd, kind, category=cat, area=area, budget=budget)
            steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget"}))
            near = [a for a in AREAS if a.lower() in NEARBY.get(area.lower(), []) and by.get((cat, a, kind))]
            if near and rnd.random() < 0.4:
                a2 = rnd.choice(near)
                steps.append(Step(f"What about {a2}?", w.copy(area=a2), {"area"}))
            else:
                steps.append(Step(f"Ok, I can stretch to {money(_round_budget(cheapest), rnd, cat == 'rent')}", w.copy(budget=_round_budget(cheapest)), {"budget"}))
        elif s == "kind_not_in_area":
            cat = rnd.choice(["sale", "rent"])
            area = rnd.choice(list(AREAS))
            absent = [k for k in ("land", "flat", "terrace", "semi", "detached", "bungalow", "penthouse", "mini-flat") if not by.get((cat, area, k))]
            if not absent:
                absent = ["penthouse"]
            kind = rnd.choice(absent)
            w = want(rnd, kind, category=cat, area=area, budget=_round_budget(rnd.uniform(1, 3) * (SALE_M if cat == "sale" else RENT_M)[AREAS[area][0]].get(kind, (50, 100))[1] * 1e6))
            steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget"}))
        elif s == "too_many_beds":
            cat, area, kind = rnd.choice([k for k in by if k[2] in HOUSES])
            top = max(x["attributes"].get("bedrooms") or 0 for x in by[(cat, area, kind)])
            w = want(rnd, kind, category=cat, area=area, beds=top + 2,
                     budget=_round_budget(max(x["price_minor"] for x in by[(cat, area, kind)]) / 100 * 1.2))
            steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget", "beds"}))
        elif s in ("area_not_covered", "area_unknown"):
            area = rnd.choice(NOT_COVERED_KNOWN if s == "area_not_covered" else UNKNOWN_AREAS)
            cat, kind = rnd.choice([("sale", "land"), ("rent", "flat"), ("sale", "detached"), ("rent", "mini-flat")])
            w = want(rnd, kind, category=cat, area=area, budget=_round_budget(rnd.uniform(20, 80) * 1e6 if cat == "sale" else rnd.uniform(1, 4) * 1e6))
            steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget"}))
        elif s == "vague":
            w = Want()
            steps.append(Step(opening(rnd, w), w, set()))
            area = rnd.choice(list(AREAS))
            w2 = Want(category="rent", kind="flat", phrase="flat", types={"flat"}, area=area, beds=rnd.choice([2, 3]), budget=_round_budget(RENT_M[AREAS[area][0]]["flat"][1] * 1e6))
            steps.append(Step(f"I need a {w2.beds} bedroom flat to rent in {area}, my budget is {money(w2.budget, rnd, True)}", w2, {"category", "kind", "area", "budget", "beds"}))
        elif s == "many":
            area = rnd.choice(["Gwarinpa", "Gwarinpa", "Kubwa", "Maitama", "Wuse 2", "Lugbe"])
            pool = [x for x in avail if x["location"] == area and x["category"] == "sale" and x["_kind"] in HOUSES]
            budget = _round_budget(sorted(x["price_minor"] for x in pool)[int(len(pool) * 0.8)] / 100) if pool else 300_000_000
            w = Want(category="sale", kind="duplex", phrase="duplex", types={"duplex"}, area=area, budget=budget)
            steps.append(Step(opening(rnd, w), w, {"category", "kind", "area", "budget"}))
            steps.append(Step("Please send me pictures of the first one", w, set(), intent="share"))
        custs.append(Customer(phone, name, s, steps))
    return custs


# ── the run ─────────────────────────────────────────────────────────────────────
@dataclass
class Meter:
    context_s: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    db_s: float = 0.0


def _limit_messages(custs: list, max_messages: int) -> list:
    """Customer 0 (the Kuje case), then one customer per kind of request in turn, until the message budget is spent."""
    if not max_messages:
        return custs
    queues: dict[str, list] = {}
    for c in custs[1:]:
        queues.setdefault(c.scenario, []).append(c)
    picked, total = [custs[0]], len(custs[0].steps)
    while any(queues.values()):
        for q in list(queues.values()):
            if q:
                c = q.pop(0)
                if total + len(c.steps) <= max_messages:
                    picked.append(c); total += len(c.steps)
        if total >= max_messages - 1:
            break
    return picked


async def run(customers: int, concurrency: int, seed: int, scale: float, *, live=None, max_messages: int = 0, scenarios: Optional[set] = None) -> dict:
    rnd = random.Random(seed)
    cfg = lagos_config()
    cfg.identity.name = "Capital Homes Abuja"
    cfg.communication.greeting = "Welcome to Capital Homes Abuja! 🏡 Are you looking to rent or buy, and in which area?"
    cfg.inventory.nearby = {**cfg.inventory.nearby, **NEARBY}
    w = await make_world(cfg, tenant_name="capital-homes")
    stock = make_stock(rnd, scale)
    t0 = time.perf_counter()
    for l in stock:
        row = {k: v for k, v in l.items() if not k.startswith("_")}
        l["id"] = (await w.tdb.table("listings").insert(row).execute()).data[0]["id"]
    forget_vocab(w.tid)
    load_s = time.perf_counter() - t0
    custs = make_customers(rnd, stock, customers)
    if scenarios:
        custs = custs[:1] + [c for c in custs[1:] if c.scenario in scenarios]
    custs = _limit_messages(custs, max_messages)
    by_phone = {c.phone: c for c in custs}
    current: dict[str, Step] = {}

    # the stand-in model: records what the code gave it, proposes the customer's next action, writes no real reply
    async def interpret(tenant_id, *, system, prompt):
        step = current[PHONE.get()]
        step.block = system.split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0] if "PROPERTY SEARCH" in system else ""
        if step.intent == "share" and "[L1]" in step.block:
            return Interpretation(reply="Here it is 👇", actions=[Action(function="share_listing", args={"ref": "L1"})])
        if step.intent == "book":
            return Interpretation(reply="", actions=[Action(function="request_booking", args={"preferred_time": "Saturday 11am"})])
        return Interpretation(reply="(the AI model's reply would be here)")
    from tests.fakes import InterpretResult
    async def _interp(tenant_id, *, system, prompt):
        return InterpretResult(await interpret(tenant_id, system=system, prompt=prompt), "sim")
    w.llm.interpret = _interp
    if live is not None:                                 # the REAL model writes the reply and chooses the actions
        pace, pacing, last_call = float(getattr(live, "pace", 0) or 0), asyncio.Lock(), [0.0]

        async def _live(tenant_id, *, system, prompt):
            step = current[PHONE.get()]
            step.block = system.split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0] if "PROPERTY SEARCH" in system else ""
            async with pacing:                           # stay under the provider's tokens-per-minute limit (Groq on_demand: 8,000)
                wait = last_call[0] + pace - time.perf_counter()
                if wait > 0:
                    await asyncio.sleep(wait)
                last_call[0] = time.perf_counter()
            t = time.perf_counter()
            r = await live.interpret(tenant_id, system=system, prompt=prompt)
            step.model_s, step.provider, step.degraded = time.perf_counter() - t, r.provider, r.degraded
            step.actions = [(a.function, dict(a.args or {})) for a in r.interpretation.actions]
            return r
        w.llm.interpret = _live

    meter = Meter()
    orig_ctx, orig_cands = ListingsCapability.context, ListingsCapability._candidates
    async def timed_ctx(self, turn):
        t = time.perf_counter()
        try:
            return await orig_ctx(self, turn)
        finally:
            meter.context_s.append(time.perf_counter() - t)
    async def counted(self, turn, req, *, any_price=False, in_area=True):
        rows = await orig_cands(self, turn, req, any_price=any_price, in_area=in_area)
        meter.rows.append(len(rows))
        return rows
    ListingsCapability.context, ListingsCapability._candidates = timed_ctx, counted
    from tests.fakes import FakeQuery                    # how much of the time is the in-memory database (Postgres does that work in production)
    orig_exec = FakeQuery.execute
    async def timed_exec(self):
        t = time.perf_counter()
        try:
            return await orig_exec(self)
        finally:
            meter.db_s += time.perf_counter() - t
    FakeQuery.execute = timed_exec

    gate = asyncio.Semaphore(concurrency)
    errors: list[str] = []

    async def chat(c: Customer):
        async with gate:
            PHONE.set(c.phone)
            for st in c.steps:
                current[c.phone] = st
                w.clock.advance(seconds=45)
                t = time.perf_counter()
                n_sent, n_media = len(w.adapter.texts(c.phone)), sum(1 for m in w.adapter.media if m[0] == c.phone)
                try:
                    out = await w.send(st.text, c.phone, name=c.name)
                    st.outcome = out.status
                except Exception as e:                        # a crash is a finding, not the end of the run
                    st.outcome = "error"
                    errors.append(f"{c.scenario}: {st.text[:60]!r}: {type(e).__name__}: {e}"[:300])
                st.seconds = time.perf_counter() - t
                st.sent = w.adapter.texts(c.phone)[n_sent:]
                st.media = sum(1 for m in w.adapter.media if m[0] == c.phone) - n_media
                row = (await w.tdb.table("contacts").select("attributes").eq("phone", c.phone).limit(1).execute()).data
                st.req = copy.deepcopy(((row[0].get("attributes") or {}).get("listing_req") or {}) if row else {})   # a snapshot: the next message changes it
                await asyncio.sleep(0)

    t1 = time.perf_counter()
    try:
        await asyncio.gather(*(chat(c) for c in custs))
    finally:
        ListingsCapability.context, ListingsCapability._candidates = orig_ctx, orig_cands
        FakeQuery.execute = orig_exec
    wall = time.perf_counter() - t1
    return {"world": w, "stock": stock, "customers": custs, "wall": wall, "load_s": load_s, "meter": meter, "errors": errors,
            "concurrency": concurrency, "seed": seed}


# ── checks ──────────────────────────────────────────────────────────────────────
REF_RE = re.compile(r"\b(?:%s)-\d{3}\b" % "|".join(CODE.values()))


def _engine_exact(block: str) -> Optional[int]:
    m = re.search(r"MATCHES \((at least )?(\d+) exact", block)
    if m:
        return -int(m.group(2)) if m.group(1) else int(m.group(2))          # negative = "at least" (a floor, not a total)
    if "MATCHES: none" in block:
        return 0
    return None


def _understood(st: Step) -> dict:
    """field -> True/False for each field this message stated."""
    r, w, out = st.req, st.want, {}
    for f in st.stated:
        if f == "category":
            out[f] = r.get("category") == w.category
        elif f == "kind":
            groups = [set(g) for g in (r.get("type_groups") or [])] or ([set(r.get("item_types"))] if r.get("item_types") else [])
            out[f] = any(g == w.types for g in groups)
        elif f == "area":
            out[f] = w.area.lower() in [x.lower() for x in r.get("locations") or []]
        elif f == "budget":
            mx = r.get("max_price_minor")
            out[f] = bool(mx) and abs(mx - w.budget * 100) <= w.budget          # within 1%
        elif f == "beds":
            out[f] = float(((r.get("attrs") or {}).get("bedrooms") or {}).get("value") or 0) == float(w.beds)
    return out


def _want_from_req(r: dict) -> Optional[Want]:
    """The code's own understanding, in the oracle's terms (to judge the MATCHER separately from the reading of the message)."""
    if not r:
        return None
    groups = [set(g) for g in (r.get("type_groups") or [])]
    if len(groups) > 1 or len(r.get("locations") or []) > 1 or r.get("excluded_types"):
        return None                                                       # "flat or duplex", two areas: not modelled by the oracle
    beds = ((r.get("attrs") or {}).get("bedrooms") or {}).get("value")
    must = [m.split(":", 1)[1] for m in r.get("must") or [] if str(m).startswith("feature:")]
    if len(must) > 1 or set(r.get("attrs") or {}) - {"bedrooms"}:
        return None
    return Want(category=r.get("category"), types=groups[0] if groups else None, area=(r.get("locations") or [None])[0],
                budget=(r["max_price_minor"] // 100) if r.get("max_price_minor") else None, beds=int(beds) if beds else None, must=must[0] if must else None)


def analyse(res: dict, samples: int) -> str:
    stock, custs, meter, w = res["stock"], res["customers"], res["meter"], res["world"]
    inv = w.cap("listings").inv
    steps = [(c, st) for c in custs for st in c.steps]
    avail = [l for l in stock if l["status"] == "available"]
    titles = [l["title"] for l in stock]
    und = defaultdict(lambda: [0, 0]); und_miss = defaultdict(list)
    honest = [0, 0]; honest_miss = []
    e2e = [0, 0]
    guide = Counter(); guide_miss = []
    many = Counter(); many_miss = []
    leaks = []
    sizes = []
    for c, st in steps:
        sizes.append(len(st.block))
        for f, ok in _understood(st).items():
            und[f][0] += ok; und[f][1] += 1
            if not ok:
                und_miss[f].append(f"{st.text!r} -> understood: {L.describe_req({**L.empty_req(), **st.req}, inv) or 'nothing'}")
        n_engine = _engine_exact(st.block)
        mine = _want_from_req(st.req)
        floor = n_engine is not None and n_engine < 0
        if floor:
            guide["searches over more records than one read: told 'at least'"] += 1
            n_engine = -n_engine
        if n_engine is not None and mine is not None:
            n_oracle = len(oracle(stock, mine))
            honest[1] += 1
            if n_oracle == n_engine or (floor and n_oracle >= n_engine):
                honest[0] += 1
            else:
                honest_miss.append(f"{st.text!r}: assistant given {n_engine} exact, independent search finds {n_oracle} "
                                   f"(understood as: {L.describe_req({**L.empty_req(), **st.req}, inv)})")
        if n_engine is not None and st.stated:
            e2e[1] += 1
            e2e[0] += (n_engine > 0) == (len(oracle(stock, st.want)) > 0)
        if n_engine == 0 and mine is not None:
            guide["no exact match"] += 1
            has = "CLOSEST WE HAVE" in st.block or "NOTHING CLOSE" in st.block
            guide["given the closest REAL options or a plain 'nothing close'"] += has
            if not has:
                guide_miss.append(f"{st.text!r}: no closest options in the block")
            closest = st.block.split("CLOSEST WE HAVE", 1)[1].split("THE GENERAL PICTURE", 1)[0].split("HOW TO ANSWER", 1)[0] if "CLOSEST WE HAVE" in st.block else ""
            lines = [x for x in closest.splitlines() if re.match(r"\[L\d+\]", x.strip())]
            if lines:
                guide["  ...named (2-3 options)"] += 1 <= len(lines) <= 3
                other = {"rent": "for sale", "sale": "for rent"}.get(mine.category or "")
                if other and any(other in x for x in lines):
                    guide_miss.append(f"{st.text!r}: a closest option from the other market ({other})")
                else:
                    guide["  ...all in the market they asked for"] += 1
            if mine.budget and [l for l in oracle(stock, mine, drop="price") if l["price_minor"] > mine.budget * 100]:
                guide["expected 'higher budget' line"] += 1
                if "at a higher budget" in st.block:
                    guide["  ...present"] += 1
                else:
                    guide_miss.append(f"{st.text!r}: the same thing exists above the budget, but no 'higher budget' line")
            if mine.area and [l for l in oracle(stock, mine, drop="location") if l["location"].lower() != mine.area.lower()]:
                guide["expected 'other areas' line"] += 1
                if "in other areas" in st.block:
                    guide["  ...present "] += 1
                else:
                    guide_miss.append(f"{st.text!r}: the same thing exists within budget elsewhere, but no 'other areas' line")
            inst = st.block.split("THE GENERAL PICTURE", 1)[1].split("HOW TO ANSWER", 1)[0] if "THE GENERAL PICTURE" in st.block else ""
            if inst:
                hit = [t for t in titles if t in inst] + REF_RE.findall(inst)
                if hit:
                    leaks.append(f"{st.text!r}: overview names {hit[:3]}")
        if "NOT SAID which of" in st.block:
            guide["buy/rent not said: search narrowed to one market (and said so)"] += 1
        if n_engine is not None and n_engine >= 6:
            many["6+ exact matches"] += 1
            if "AT A GLANCE" in st.block:
                many["  summary line present"] += 1
            else:
                many_miss.append(f"{st.text!r}: {n_engine} exact but no summary")
            shown = re.findall(r"^\s*\[L\d+\] (.*)$", st.block.split("MATCHES", 1)[1], re.M) if "MATCHES" in st.block else []
            many["  listings put in front of the model (max)"] = max(many["  listings put in front of the model (max)"], len(shown))
            glance = st.block.split("AT A GLANCE", 1)[1].splitlines()[0] if "AT A GLANCE" in st.block else ""
            on_offer = len(re.findall(r"(?:terrace|semi-detached|detached) duplex \(\d+\)", glance))
            kinds = {(re.search(r"(Terrace|Semi-Detached|Detached) Duplex", s) or [None, None])[0] for s in shown[:4]}
            if on_offer >= 2:                                        # variety is only possible when the matches come in 2+ kinds
                many["  with 2+ kinds on offer"] += 1
                many["  ...and the four shown include 2+ kinds"] += len(kinds - {None}) >= 2
    outcomes = Counter(st.outcome for _, st in steps)
    secs = sorted(st.seconds for _, st in steps)
    ctx = sorted(meter.context_s)
    pct = lambda xs, p: xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0
    area_count = Counter(l["location"] for l in avail)
    sizes_by_area = defaultdict(list)
    for c, st in steps:
        if st.want.area in area_count:
            sizes_by_area[st.want.area].append(len(st.block))
    warn = Counter(e["event"] for e in w.sink.events if e.get("severity") in ("WARNING", "ERROR"))
    shares = len([1 for m in w.adapter.media])
    bookings = len(w.db.rows("bookings"))
    try:
        leads = len(w.db.rows("leads"))
    except Exception:
        leads = 0

    out = [f"# Lead simulation — {len(custs)} customers, {len(steps)} messages, {res['concurrency']} at a time (seed {res['seed']})", ""]
    out += [f"Stock: {len(stock)} listings ({len(avail)} available) in {len(AREAS)} areas, from {min(area_count.values())} to {max(area_count.values())} per area "
            f"(Gwarinpa {area_count['Gwarinpa']}, Kuje {area_count['Kuje']}).", ""]
    out += ["## Outcome of every message", ""] + [f"- {k or 'none'}: {v}" for k, v in outcomes.most_common()]
    out += [f"- photos sent (share_listing): {shares} · inspection requests created: {bookings}" + (f" · leads: {leads}" if leads else "")]
    if res["errors"]:
        out += ["", "**Crashes:**"] + [f"- {e}" for e in res["errors"][:10]]
    out += ["", "## Understanding: did the code read what the customer said?", "", "| field | understood | of |", "|---|---|---|"]
    for f in ("category", "kind", "area", "budget", "beds"):
        if und[f][1]:
            out.append(f"| {f} | {und[f][0]} ({und[f][0] * 100 // und[f][1]}%) | {und[f][1]} |")
    for f, miss in und_miss.items():
        out += ["", f"Missed **{f}** ({len(miss)}), first few:"] + [f"- {m}" for m in miss[:6]]
    out += ["", "## Honesty: exact matches given to the assistant vs an independent search of the stock", ""]
    out += [f"- same count: **{honest[0]} of {honest[1]}** messages (judged on what the code understood)"]
    out += [f"- end to end (on what the customer MEANT): 'something fits' / 'nothing fits' agrees in {e2e[0]} of {e2e[1]}"]
    out += [f"- {m}" for m in honest_miss[:8]]
    out += ["", "## Guidance when nothing fits exactly", ""] + [f"- {k}: {v}" for k, v in guide.items()]
    out += [f"- listing names or refs inside the general picture: **{len(leaks)}**"] + [f"  - {x}" for x in leaks[:5]]
    out += [f"- {m}" for m in guide_miss[:8]]
    out += ["", "## Plenty of matches", ""] + [f"- {k}: {v}" for k, v in many.items()] + [f"- {m}" for m in many_miss[:5]]
    out += ["", "## Size of what the assistant is given (characters of the search block)", ""]
    out += [f"- all messages: median {statistics.median(sizes):.0f}, 95th percentile {pct(sorted(sizes), .95)}, max {max(sizes)}"]
    for a in sorted(sizes_by_area, key=lambda a: area_count[a]):
        if a in ("Dawaki", "Kuje", "Lugbe", "Maitama", "Gwarinpa"):
            out.append(f"- {a} ({area_count[a]} listings): max {max(sizes_by_area[a])}")
    out += ["", "## Speed (this code only; database and AI model are in memory here)", ""]
    out += [f"- {len(steps)} messages in {res['wall']:.1f} s with {res['concurrency']} customers at once = {len(steps) / res['wall']:.0f} messages/s on one process",
            f"- per message, end to end through the pipeline: median {statistics.median(secs) * 1000:.0f} ms, 95th percentile {pct(secs, .95) * 1000:.0f} ms, max {secs[-1] * 1000:.0f} ms"
            " (includes waiting for the CPU behind the other customers)",
            f"- the property search itself (parse, match, rank, overview): median {statistics.median(ctx) * 1000:.1f} ms, 95th percentile {pct(ctx, .95) * 1000:.1f} ms, max {ctx[-1] * 1000:.1f} ms",
            f"- of all that time, the in-memory stand-in for the database took {meter.db_s:.1f} s ({meter.db_s * 100 / res['wall']:.0f}%); in production Postgres does "
            "that work and the time is network round trips instead",
            f"- records read per search: median {statistics.median(meter.rows):.0f}, max {max(meter.rows)} (only the asked-for area and the areas next to it are read)"]
    if warn:
        out += ["", "## Warnings and errors logged", ""] + [f"- {k}: {v}" for k, v in warn.most_common()]
    out += ["", f"## Sample conversations (what the assistant was GIVEN; the wording of its reply comes from the AI model)", ""]
    picked, seen = [], set()
    for c in custs:
        if c.scenario not in seen or c is custs[0]:
            picked.append(c); seen.add(c.scenario)
        if len(picked) >= samples:
            break
    for c in picked:
        out += [f"### {c.scenario.replace('_', ' ')}", ""]
        for st in c.steps:
            out.append(f"**Customer:** {st.text}")
            b = "\n".join(x.rstrip() for x in st.block.strip().splitlines()[1:] if x.strip() and not x.startswith("HOW TO ANSWER"))
            out += ["```", b[:1800] + ("\n…" if len(b) > 1800 else ""), "```"] if b else ["_(no property search for this message: " + (st.outcome or "?") + ")_"]
        out.append("")
    return "\n".join(out)


# ── --live-model: read what the REAL model said ─────────────────────────────────
INTERNAL = re.compile(r"\[L\d+\]|EXACT MATCH|CLOSE, NOT EXACT|PROPERTY SEARCH|CLOSEST WE HAVE|GENERAL PICTURE|HOW TO ANSWER|HOW TO LEAD|NOT SAID which"
                      r"|AREA WITH NO RECORDS|CUSTOMER WANTS|MATCHES \(", re.I)
_MONEY = re.compile(r"(?:₦|\bN|\bNGN\s?)(\d[\d,]*(?:\.\d+)?)\s*(m\b|million|mil\b|k\b|thousand|b\b|bn\b|billion)?"
                    r"|(\d[\d,]*(?:\.\d+)?)\s*(million|m\b|bn\b|billion)(?:\s*naira)?", re.I)
_SCALE = {"m": 1e6, "million": 1e6, "mil": 1e6, "k": 1e3, "thousand": 1e3, "b": 1e9, "bn": 1e9, "billion": 1e9}
NO_EXACT_WORDS = re.compile(r"\b(don['’]?t|do not|doesn['’]?t|didn['’]?t|haven['’]?t|no)\b.{0,40}\b(have|any|available|listed|match|matches|on (?:our )?(?:books|list))"
                            r"|\b(nothing|none)\b|\bnot (?:at the moment|right now|currently|available)|\bunfortunately\b|\bcouldn['’]?t find\b"
                            r"|\bclosest\b|\bnearest\b|\babove (?:your|the) budget\b", re.I)


def _amounts(text: str) -> list[float]:
    out = []
    for m in _MONEY.finditer(text or ""):
        num, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        try:
            v = float(num.replace(",", ""))
        except ValueError:
            continue
        v *= _SCALE.get((unit or "").lower(), 1)
        if v >= 10_000:                                     # a price, not "3 bedrooms" or "1 of 2"
            out.append(v)
    return out


def live_report(res: dict, live) -> str:
    custs, stock = res["customers"], res["stock"]
    titles = sorted({l["title"] for l in stock}, key=len, reverse=True)
    steps = [st for c in custs for st in c.steps]
    model_steps = [st for st in steps if st.provider]
    flags: list[str] = []
    n_leak = n_named = n_money = n_honest = n_noexact = n_multiq = n_share_bad = 0
    for c in custs:
        known_amounts: list[float] = []
        shown_titles: set = set()
        for i, st in enumerate(c.steps):
            reply = "\n".join(t for t in st.sent if not re.search(r"^Ref: ", t, re.M))   # the property card share_listing sends is the system's, not the model's
            known_amounts += _amounts(st.text) + _amounts(st.block)
            shown_titles |= {t for t in titles if re.search(r"\] " + re.escape(t) + r" —", st.block)}
            where = f"{c.scenario}, message {i + 1} ({st.text[:50]!r})"
            if not st.provider:
                continue
            if INTERNAL.search(reply):
                n_leak += 1; flags.append(f"internal wording in the reply: {where}: {INTERNAL.search(reply).group(0)!r}")
            rest = reply.lower()
            for t in sorted(shown_titles, key=len, reverse=True):          # "..., Gwarinpa Gardens" was shown: its shorter cousin "..., Gwarinpa" isn't named
                rest = rest.replace(t.lower(), " ")
            named = [t for t in titles if re.search(r"(?<![\w-])" + re.escape(t.lower()) + r"(?![\w-])", rest)]
            if named:
                n_named += 1; flags.append(f"named a listing it was not given as a match: {where}: {named[:2]}")
            odd = [v for v in _amounts(reply) if not any(abs(v - k) <= 0.05 * k for k in known_amounts)]
            if odd:
                n_money += 1; flags.append(f"amount not found in what it was given: {where}: " + ", ".join(f"₦{v:,.0f}" for v in odd[:3]))
            no_exact = _engine_exact(st.block) == 0
            if no_exact:
                n_noexact += 1
                if NO_EXACT_WORDS.search(reply):
                    n_honest += 1
                else:
                    flags.append(f"no exact match, and the reply doesn't clearly say so (read it): {where}")
            if reply.count("?") > 1:
                n_multiq += 1; flags.append(f"{reply.count('?')} questions in one reply: {where}")
            for f, args in st.actions:
                if f == "share_listing" and args.get("ref") and f"[{args.get('ref')}]" not in st.block:
                    n_share_bad += 1; flags.append(f"shared a ref that was not in its matches: {where}: {args}")
    secs = [st.model_s for st in model_steps]
    lens = [len("\n".join(st.sent)) for st in model_steps]
    prov: dict[str, int] = {}
    for st in model_steps:
        prov[st.provider] = prov.get(st.provider, 0) + 1
    names = ", ".join(f"{p.name} ({getattr(p, 'model', '')})" for p in live.providers)
    out = [f"# Live model check: {len(custs)} customers, {len(steps)} messages (seed {res['seed']})", "",
           f"Providers, in production order: {names}. Answered by: " + ", ".join(f"{k} {v}" for k, v in sorted(prov.items())) + ".",
           "Everything except the model call was in memory: invented agency, listings and customers; nothing stored or sent.", "",
           "## Automatic checks", "",
           "| check | result |", "|---|---|",
           f"| messages answered by the model | {len(model_steps)} (the others were greetings or hand-offs the code answers itself) |",
           f"| fell back to the safe reply (model answer unusable) | {sum(st.degraded for st in model_steps)} |",
           f"| internal wording leaked into a reply | {n_leak} |",
           f"| named a listing it was not given as a match | {n_named} |",
           f"| quoted an amount that isn't in what it was given (within 5%) | {n_money} |",
           f"| no exact match and the reply says so plainly | {n_honest} of {n_noexact} |",
           f"| more than one question in a reply | {n_multiq} |",
           f"| shared a listing that wasn't among its matches | {n_share_bad} |",
           f"| photos sent | {sum(st.media for st in steps)} |",
           f"| model time per reply | median {statistics.median(secs):.1f} s, max {max(secs):.1f} s |" if secs else "| model time | - |",
           f"| reply length | median {statistics.median(lens):.0f} characters, max {max(lens)} |" if lens else "| reply length | - |", ""]
    if flags:
        out += ["Flagged for a human to read:", ""] + [f"- {f}" for f in flags] + [""]
    out += ["## Conversations", "", "Each customer message, the search's headline (what the code understood and found), and the reply exactly as the "
            "customer would have received it.", ""]
    for c in custs:
        out += [f"### {c.scenario.replace('_', ' ')}", ""]
        for st in c.steps:
            out.append(f"**Customer:** {st.text}  ")
            head = [ln for ln in st.block.splitlines() if ln.startswith(("CUSTOMER WANTS", "MATCHES", "AREA WITH NO RECORDS", "NOT SAID", "CLOSEST WE HAVE", "AT LEAST", "NOTHING CLOSE"))
                    or re.match(r"\d+ EXACT MATCHES", ln)]
            if head:
                out.append("*Search:* " + " · ".join(h.split(" — ")[0].split(". ")[0][:140] for h in head) + "  ")
            for t in st.sent:
                out.append("**Reply:** " + t.replace("\n", "  \n") + "  ")
            if st.media:
                out.append(f"*({st.media} photo/video sent)*  ")
            if st.actions:
                out.append("*Actions:* " + ", ".join(f"{f}({', '.join(f'{k}={v}' for k, v in a.items())})" for f, a in st.actions) + "  ")
            if st.provider:
                out.append(f"*{st.provider}, {st.model_s:.1f} s*")
            out.append("")
    sink = getattr(live, "sink", None)
    if sink and sink.events:                              # why a provider failed or was slow (keys masked, in case an error echoes one)
        counts: dict[str, int] = {}
        for e in sink.events:
            k = f"{e['event']} ({(e.get('metadata') or {}).get('provider', '')})"
            counts[k] = counts.get(k, 0) + 1
        mask = lambda x: re.sub(r"(gsk_|AIza|sk-)[\w-]{6,}", r"\1…", str(x))
        out += ["## Model events", ""] + [f"- {k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])] + ["", "First few, in full:", ""]
        out += [f"- {e['event']}: " + mask({k: v for k, v in (e.get("metadata") or {}).items()})[:400] for e in sink.events[:8]] + [""]
    if res["errors"]:
        out += ["## Errors", ""] + [f"- {e}" for e in res["errors"]]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--customers", type=int, default=300)
    ap.add_argument("--concurrency", type=int, default=40)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--scale", type=float, default=1.0, help="multiply the number of listings per area")
    ap.add_argument("--samples", type=int, default=8)
    ap.add_argument("--out", default="", help="also write the report to this file")
    ap.add_argument("--live-model", action="store_true", help="use the REAL AI model from .env for the replies (costs money; needs --max-messages)")
    ap.add_argument("--max-messages", type=int, default=0, help="stop after about this many customer messages")
    ap.add_argument("--scenarios", default="", help="only these kinds of request, comma-separated (customer 0, the Kuje case, is always included)")
    ap.add_argument("--pace", type=float, default=30.0, help="--live-model: seconds between model calls (a turn is ~3,500 tokens; Groq's free tier allows 8,000 a minute)")
    a = ap.parse_args()
    live = None
    if a.live_model:
        if not 0 < a.max_messages <= 60:
            ap.error("--live-model needs --max-messages between 1 and 60")
        from hooze.llm.gateway import build_default_gateway
        from hooze.settings import Settings
        from hooze.kernel.events import EventBus, MemorySink
        live_sink = MemorySink()
        live = build_default_gateway(Settings(), events=EventBus([live_sink]))   # AI keys only; the database settings in .env are never touched
        live.sink, live.pace = live_sink, a.pace
        if not live.providers:
            ap.error("no AI key in .env (GEMINI_API_KEY or GROQ_API_KEY)")
        a.customers, a.concurrency = max(a.customers if a.customers != 300 else 0, 60), min(a.concurrency, 3)
    res = asyncio.run(run(a.customers, a.concurrency, a.seed, a.scale, live=live, max_messages=a.max_messages,
                          scenarios={x.strip() for x in a.scenarios.split(",") if x.strip()}))
    report = live_report(res, live) if live else analyse(res, a.samples)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(report + "\n")
    sys.stdout.write(report + "\n")


if __name__ == "__main__":
    main()
