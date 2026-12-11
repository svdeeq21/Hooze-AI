"""Recommendations: what the assistant is given when nothing fits exactly (a general picture of what IS there, computed from the records,
never naming a listing), and which few it shows when many fit (varied, not near copies). Everything asserted is what CODE puts in the
prompt; the model is scripted."""
import random
import re

import pytest

from hooze.capabilities import recommend
from hooze.capabilities.listings import Inv, Match, area_filter, empty_req, evaluate, forget_vocab, listing_types, rank, unknown_place
from hooze.config_engine.presets import REAL_ESTATE_INVENTORY
from tests.conftest import CUSTOMER, make_world
from tests.portal_world import _l, lagos_config, seed_portal


def abuja_config():
    cfg = lagos_config()
    cfg.inventory.nearby = {**cfg.inventory.nearby, "kuje": ["gwagwalada", "kuchiyako"]}
    return cfg


KUJE = [
    _l("KJ-L1", "Dry Land, Kuje Extension", "sale", "land", 70_000_000, "Kuje", None, city="Abuja"),
    _l("KJ-L2", "600sqm Plot, Kuje Central", "sale", "land", 85_000_000, "Kuje", None, city="Abuja"),
    _l("KJ-L3", "Corner Plot, Kuje", "sale", "land", 95_000_000, "Kuje", None, city="Abuja"),
    _l("KJ-H1", "3-Bed Terrace, Kuje Gardens", "sale", "terrace", 150_000_000, "Kuje", 3, city="Abuja", features=["security", "bq"]),
    _l("KJ-H2", "3-Bed Semi-Detached Duplex, Kuje", "sale", "semi-detached", 160_000_000, "Kuje", 3, city="Abuja", features=["security"]),
    _l("KJ-H3", "4-Bed Semi-Detached Duplex, Kuje Hills", "sale", "semi-detached", 210_000_000, "Kuje", 4, city="Abuja", features=["pool", "bq"]),
    _l("KJ-H4", "5-Bed Detached Duplex, Kuje Hills", "sale", "detached", 260_000_000, "Kuje", 5, city="Abuja", features=["pool", "gym", "bq"]),
    _l("KJ-H5", "5-Bed Detached Duplex with Cinema, Kuje", "sale", "detached", 300_000_000, "Kuje", 5, city="Abuja", features=["pool", "bq"]),
    _l("KJ-R1", "2-Bed Flat, Kuje", "rent", "flat", 1_500_000, "Kuje", 2, period="year", city="Abuja"),
    _l("GW-L1", "Half Plot, Gwagwalada", "sale", "land", 40_000_000, "Gwagwalada", None, city="Abuja"),
    _l("LG-L1", "Plot, Lugbe", "sale", "land", 30_000_000, "Lugbe", None, city="Abuja"),
    _l("LG-L2", "Plot by the Expressway, Lugbe", "sale", "land", 45_000_000, "Lugbe", None, city="Abuja"),
]


@pytest.fixture
async def abuja():
    w = await make_world(abuja_config(), tenant_name="abuja-homes")
    w.seed = await seed_portal(w)
    for l in KUJE:
        await w.tdb.table("listings").insert(l).execute()
    send = w.send
    async def paced(text, *a, **k):
        w.clock.advance(seconds=40)
        return await send(text, *a, **k)
    w.send = paced
    return w


def block(w) -> str:
    return w.llm.calls[-1]["system"].split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0]


def instead(w) -> str:
    return block(w).split("THE GENERAL PICTURE", 1)[1].split("HOW TO ANSWER", 1)[0]


def closest(w) -> str:
    return block(w).split("CLOSEST WE HAVE", 1)[1].split("THE GENERAL PICTURE", 1)[0]


async def test_land_in_kuje_for_50m_gets_the_honest_picture_of_what_kuje_and_its_neighbours_offer(abuja):
    w = abuja
    w.llm.say("Let me check.")
    await w.send("Good evening. I'm looking to buy land in Kuje, my budget is 50 million")
    b = block(w)
    assert "CUSTOMER WANTS: sale · land · in Kuje · up to ₦50,000,000" in b
    assert "(0 exact" in b or "MATCHES: none" in b
    pic = instead(w)
    # the smallest stretch first: the same land in Kuje, at a higher budget
    lines = [l.strip() for l in pic.splitlines() if l.strip()]
    assert lines[1].startswith("• land in Kuje at a higher budget: 3 available, ₦70m–₦95m (the lowest is about 40% above their budget)")
    # the same budget, other areas: the nearby one first
    assert "land within ₦50m in other areas: Gwagwalada (nearby): 1, from ₦40m; Lugbe: 2, from ₦30m" in pic
    assert "other kinds" not in pic                          # nothing else in Kuje within ₦50m: no line pretending otherwise
    # everything in Kuje, by budget: land in one band, houses in others (natural gaps in price), with what the money buys
    assert "everything available in Kuje: 8, ₦70m–₦300m, by budget:" in pic
    bands = [l for l in lines if l.startswith("–")]
    assert len(bands) == 3 and bands[0].startswith("– ₦70m–₦95m · land (3)")
    assert "₦150m–₦160m" in bands[1] and "terrace (1)" in bands[1] and "3 bedrooms" in bands[1] and "security (all)" in bands[1]
    assert "₦210m–₦300m" in bands[2] and "detached duplex (2), semi-detached duplex (1)" in bands[2] and "4–5 bedrooms" in bands[2] and "pool (all)" in bands[2]
    # a general picture: no titles or refs of the records it summarises; the yearly rental in Kuje is not mixed into sale prices
    for l in KUJE:
        assert l["title"] not in pic and l["ref"] not in pic
    assert "₦1.5m" not in pic and "flat" not in pic
    assert "HOW TO ANSWER" in b and "ONE question" in b
    # ...and the closest REAL plots are named, nearest first: next door within budget, then the cheapest in Kuje itself (demo review, Dec 2026)
    near = re.findall(r"\[L\d\] ([^—]+) —", closest(w))
    assert [t.strip() for t in near[:2]] == ["Half Plot, Gwagwalada", "Dry Land, Kuje Extension"] and len(near) == 3
    assert "close to Kuje rather than in it" in closest(w) and "about 40% above the ₦50m budget" in closest(w)
    assert "Never offer to search" not in b and "NEVER offer to search, look around, check other or surrounding areas" in b


async def test_an_exact_match_means_no_overview_and_plenty_of_matches_means_a_summary_and_variety(abuja):
    w = abuja
    w.llm.say("Here you go.")
    await w.send("I want to buy land in Lugbe, up to 50 million")
    b = block(w)
    assert "CLOSEST WE HAVE" not in b and "THE GENERAL PICTURE" not in b and "(2 exact" in b
    # forty houses in Gwarinpa: the assistant gets the whole picture in one line and four different ones to show
    rnd = random.Random(7)
    kinds = [("terrace", 3), ("semi-detached", 4), ("detached", 5), ("flat", 3)]
    for i in range(40):
        kind, beds = kinds[i % 4]
        price = rnd.randrange(120, 260) * 1_000_000
        await w.tdb.table("listings").insert(_l(f"GW-{i}", f"{beds}-Bed {kind.title()} No. {i}, Gwarinpa", "sale", kind, price, "Gwarinpa", beds, city="Abuja",
                                                features=["pool"] if i % 3 == 0 else [])).execute()
    forget_vocab(w.tid)                          # the portal and the website feed do this when listings change
    w.llm.say("Plenty.")
    await w.send("Hello, I want to buy a home in Gwarinpa, budget 300 million", "2348099990000")
    b = block(w)
    assert "ALL 40 EXACT MATCHES AT A GLANCE" in b and "Don't list them all" in b
    assert "open with this picture in one line" in b and "Never reply with only a question" in b    # the live run asked "how many bedrooms?" and nothing else
    shown = re.findall(r"\[L\d\] (\d)-Bed (\S+)", b.split("AT A GLANCE", 1)[1])
    assert len(shown) >= 4 and len({k for _, k in shown[:4]}) >= 3          # four of different kinds, not four flats


def test_price_bands_split_at_the_natural_gaps_and_ranges_resist_one_outlier():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    ls = [{"price_minor": p * 100_000_000} for p in (70, 85, 95, 150, 160, 175, 230, 260, 300)]
    bands = recommend.price_bands(ls)
    assert [[l["price_minor"] // 100_000_000 for l in b] for b in bands] == [[70, 85, 95], [150, 160, 175], [230, 260, 300]]
    # prices that run on continuously still split, into equal bands, never between two equal prices
    flat = [{"price_minor": (100 + i) * 100_000_000} for i in range(12)] + [{"price_minor": 105 * 100_000_000}]
    assert all(len(b) >= 2 for b in recommend.price_bands(flat))
    # one ₦2bn mansion among 150 ordinary homes: the full range is stated, and so is where most of them are
    rnd = random.Random(1)
    many = [{"price_minor": rnd.randrange(150, 250) * 100_000_000, "item_type": "detached", "attributes": {"bedrooms": 4}} for _ in range(150)]
    many.append({"price_minor": 2_000 * 100_000_000, "item_type": "detached", "attributes": {"bedrooms": 7}})
    line = recommend.describe_group(many, inv)
    assert re.search(r"₦15\dm–₦2bn, most ₦1[56]\dm–₦2[34]\dm", line), line
    assert recommend.short_money(125_000_000_00, "NGN") == "₦125m" and recommend.short_money(1_250_000_000_00, "NGN") == "₦1.25bn"


def test_the_overview_stays_the_same_size_with_10_or_500_records_in_the_area():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    kinds = ["flat", "terrace", "semi-detached", "detached", "bungalow", "penthouse", "land", "studio"]
    def area(n):
        rnd = random.Random(n)
        return [{"id": f"x{i}", "title": f"Home {i}", "category": "sale", "status": "available", "item_type": kinds[i % len(kinds)], "location": "Lekki",
                 "price_minor": rnd.randrange(60, 900) * 100_000_000, "attributes": {"bedrooms": rnd.randint(1, 6)},
                 "features": rnd.sample(["pool", "gym", "bq", "security", "power"], 2)} for i in range(n)]
    req = {**empty_req(), "category": "sale", "item_types": ["duplex"], "type_groups": [["duplex"]], "locations": ["lekki"], "max_price_minor": 50_000_000_00}
    sizes = []
    for n in (10, 50, 100, 500):
        out = recommend.no_match_block(area(n), req, inv, describe=lambda r, i: "x")
        text = "\n".join(out)
        assert "Home " not in text                                   # never a title
        sizes.append(len(text))
        assert len(out) <= recommend.MAX_LINES + 5
    assert max(sizes) < 2 * min(sizes) and max(sizes) < 2500


def test_nothing_close_at_all_gives_no_picture_and_no_options():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    req = {**empty_req(), "category": "sale", "locations": ["kuje"], "max_price_minor": 5_000_000_00}
    assert recommend.no_match_block([], req, inv, describe=lambda r, i: "a house in Kuje") == []
    assert recommend.closest_options([], req, inv) == []


def test_variety_picks_different_kinds_and_prices_but_keeps_the_best_first():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    same = [{"id": f"f{i}", "title": f"Flat {i}", "item_type": "flat", "location": "Lekki", "price_minor": (100 + i) * 100_000_000} for i in range(10)]
    other = [{"id": "t", "title": "Terrace", "item_type": "terrace", "location": "Lekki", "price_minor": 150 * 100_000_000},
             {"id": "d", "title": "Duplex", "item_type": "detached", "location": "Ajah", "price_minor": 200 * 100_000_000}]
    ranked = [Match(l, "exact") for l in same + other]
    picked = recommend.pick_varied(ranked, 4, inv)
    assert picked[0].listing["id"] == "f0" and {"t", "d"} <= {m.listing["id"] for m in picked}
    assert recommend.pick_varied(ranked[:3], 4, inv) == ranked[:3]


def test_within_budget_the_better_use_of_the_budget_and_a_record_with_photos_rank_first():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    req = {**empty_req(), "category": "sale", "max_price_minor": 50_000_000_00}
    base = {"category": "sale", "status": "available", "item_type": "flat", "location": "Lekki"}
    cheap, near_top, near_top_photos = ({**base, "id": "a", "title": "A", "price_minor": 10_000_000_00},
                                        {**base, "id": "b", "title": "B", "price_minor": 44_000_000_00},
                                        {**base, "id": "c", "title": "C", "price_minor": 44_000_000_00, "media": [{"type": "image", "url": "https://x/1.jpg"}]})
    assert [m.listing["id"] for m in rank([cheap, near_top, near_top_photos], req, inv, set())] == ["c", "b", "a"]
    assert evaluate(cheap, req, inv).score > 0


# ── what the lead simulation (scripts/simulate_leads.py) found, now fixed ───────────────────────────────────────────────
def matches_only(w) -> str:
    return block(w).split("THE GENERAL PICTURE", 1)[0]


async def test_buy_or_rent_unsaid_follows_the_kind_or_the_budget_and_the_assistant_is_told(abuja):
    w = abuja
    w.llm.say("ok")
    await w.send("I'm looking for land in Kuje for 50 million")            # no "buy": land is only ever listed for sale here
    b = block(w)
    assert "NOT SAID which of" in b and "searched SALE only, because land is only listed for sale" in b
    assert "Nothing to check: don't ask whether it's rent or sale or shortlet." in b and "check it lightly" not in b     # only one market: nothing to ask
    m = matches_only(w)
    assert "/year" not in m                                           # no yearly rent compared with a ₦50m purchase budget
    assert "Duplex" not in m and "Terrace" not in m                   # a house is not a near miss for a plot (another family)
    assert "Half Plot, Gwagwalada" in m                               # the plot next door still is
    assert w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["listing_req"]["category"] is None    # an assumption, never saved as theirs
    # the budget decides when the kind is sold AND let: ₦50m is no yearly rent for a flat in Kuje
    await w.tdb.table("listings").insert(_l("KJ-S1", "3-Bed Flat, Kuje Gardens", "sale", "flat", 60_000_000, "Kuje", 3, city="Abuja")).execute()
    forget_vocab(w.tid)
    w.llm.say("ok")
    await w.send("Do you have a flat in Kuje for 50 million?", "2348099990001")
    b = block(w)
    assert "searched SALE only, because a budget of ₦50,000,000 fits sale prices for flat, not rent" in b and "check it lightly" in b    # a guess: may be checked
    assert "2-Bed Flat, Kuje" not in matches_only(w)                  # the ₦1.5m/year rental used to come up as an EXACT match
    assert "flat in Kuje at a higher budget: 1 available, ₦60m" in b
    # no budget and both markets on offer: nothing is assumed
    w.llm.say("ok")
    await w.send("Do you have flats in Kuje?", "2348099990002")
    assert "NOT SAID" not in block(w)


async def test_a_question_that_is_the_search_sets_the_kind_and_the_features(abuja):
    w = abuja
    w.llm.say("ok")
    await w.send("Do you have a semi-detached duplex with a pool for sale in Kuje?")
    assert "CUSTOMER WANTS: sale · semi-detached duplex · in Kuje · would like pool" in block(w)
    w.llm.say("ok")
    await w.send("una get land for Lugbe? 50m", "2348099990003")
    assert "CUSTOMER WANTS: land · in Lugbe · up to ₦50,000,000" in block(w)


async def test_an_area_with_no_records_is_kept_and_nothing_elsewhere_is_called_exact(abuja):
    w = abuja
    w.llm.say("ok")
    await w.send("Good afternoon, I dey find land to buy for Idu, my budget na 60m")
    b = block(w)
    assert "CUSTOMER WANTS: sale · land · in Idu · up to ₦60,000,000" in b
    assert 'AREA WITH NO RECORDS: they asked for "Idu"' in b and "MATCHES: none" in b and "EXACT MATCH" not in b
    assert 'call the areas below "other areas", never "nearby"' in b
    assert ("land within ₦60m in other areas (none of these is known to be near Idu: don't call them nearby): Lugbe: 2, from ₦30m; "
            "Gwagwalada: 1, from ₦40m") in instead(w)       # more choice first (neither is next to Idu), and never called "nearby"
    assert "call an area nearby only if it is marked (nearby) here" in block(w)


def test_only_a_capitalised_unknown_place_counts_as_one():
    inv = Inv.from_config(abuja_config().inventory.model_dump(), "NGN")
    vocab = {"kuje", "lugbe", "abuja", "gwagwalada"}
    assert unknown_place("a plot for Idu please", inv, vocab) == "Idu"
    assert unknown_place("a flat in Dei-Dei", inv, vocab) == "Dei-Dei"
    for text in ("Looking for Land for Sale in January for my Wife", "a flat in idu", "land in Kuje", "a house in Abuja",
                 "for Christmas", "in Kuje Extension", "a flat for Rent near Me"):
        assert unknown_place(text, inv, vocab) == "", text


def test_a_lowercase_area_counts_only_in_a_search_and_only_where_the_phrase_ends():
    inv = Inv.from_config(abuja_config().inventory.model_dump(), "NGN")
    vocab = {"kuje", "lugbe", "abuja", "gwagwalada"}
    found = lambda text: unknown_place(text, inv, vocab, searching=True)
    assert found("pls i need a plot to buy in mpape, not more than N50m.") == "Mpape"
    assert found("flat to rent in dei-dei not more than 2m") == "Dei-Dei"
    assert found("any land in idu?") == "Idu"
    assert unknown_place("any land in idu?", inv, vocab) == ""                        # not a search: lowercase never counts
    for text in ("i want to pay in installments.", "land in good condition, under 50m", "i am interested in buying.", "can i pay in cash",
                 "land in kuje for 50m", "a flat in abuja, 3m", "a plot for sale", "something in my budget", "land at least 500sqm",
                 "a flat near the market, 2m", "a house in town", "send the details in whatsapp.", "land in an estate, under 50m"):
        assert found(text) == "", text


async def test_an_area_with_nothing_of_its_own_gets_the_picture_of_the_areas_around_it(abuja):
    w = abuja
    w.llm.say("ok")
    await w.send("I want to buy land in Kuchiyako, budget 100m")      # Kuchiyako is only known as Kuje's neighbour; nothing is listed there
    pic = instead(w)
    assert "land within ₦100m in other areas: Kuje (nearby): 3, from ₦70m" in pic
    assert "everything available for sale in the areas around Kuchiyako (Kuje)" in pic or "in the areas around Kuchiyako (Kuje)" in pic


def test_three_differences_is_not_close_two_still_is():
    inv = Inv.from_config(abuja_config().inventory.model_dump(), "NGN")
    req = {**empty_req(), "category": "rent", "item_types": ["flat"], "type_groups": [["flat"]], "locations": ["kuje"], "max_price_minor": 2_000_000_00,
           "attrs": {"bedrooms": {"value": 3}}}
    two = _l("G1", "3-Bed Terrace, Gwagwalada", "rent", "terrace", 1_900_000, "Gwagwalada", 3, period="year", city="Abuja")        # area + kind
    three = _l("G2", "2-Bed Terrace, Gwagwalada", "rent", "terrace", 1_900_000, "Gwagwalada", 2, period="year", city="Abuja")      # + a bedroom short
    assert evaluate(two, req, inv).level == "close" and evaluate(three, req, inv).level == "none"


def test_families_come_from_the_preset_for_an_inventory_saved_without_them_and_never_for_other_trades():
    saved = REAL_ESTATE_INVENTORY.model_dump()
    saved.pop("type_families")                                       # an agency set up before families existed
    inv = Inv.from_config(saved, "NGN")
    assert inv.family_of["land"] == "land" and inv.family_of["duplex"] == "homes" and inv.family_of["shop"] == "commercial"
    cars = Inv.from_config({"item_types": {"suv": ["suv", "jeep"], "sedan": ["sedan", "saloon"]}}, "NGN")
    assert cars.family_of == {}                                      # no preset of its own: any kind may stand in for another, as before


def test_a_title_s_types_follow_an_edited_vocabulary():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(), "NGN")
    rec = {"title": "4-Bed Cottage, Jabi", "item_type": None}
    assert listing_types(rec, inv) == []
    edited = REAL_ESTATE_INVENTORY.model_dump()
    edited["item_types"]["duplex"] = [*edited["item_types"]["duplex"], "cottage"]
    assert listing_types(rec, Inv.from_config(edited, "NGN")) == ["duplex"]         # cached by the vocabulary's content, so never stale


async def test_an_area_search_reads_that_area_even_when_the_catalogue_is_bigger_than_one_read(abuja, monkeypatch):
    """With more records than one search reads (1,000 by default; 30 here), the newest ones used to crowd out the asked-for area."""
    from hooze.capabilities.listings import ListingsCapability
    monkeypatch.setattr(ListingsCapability, "cap", property(lambda self: 30))
    w = abuja
    for i in range(60):                                                # sixty newer sale listings, none in Kuje
        await w.tdb.table("listings").insert(_l(f"GW-{i}", f"4-Bed Terrace No. {i}, Gwarinpa", "sale", "terrace", 90_000_000 + i, "Gwarinpa", 4,
                                                city="Abuja")).execute()
    forget_vocab(w.tid)
    w.llm.say("ok")
    await w.send("I want to buy land in Kuje, budget 100 million")
    assert "MATCHES (3 exact" in block(w)                              # all three Kuje plots, read past the sixty newer records
    # no area to narrow it: the assistant is told the count is a floor, never a total
    w.llm.say("ok")
    await w.send("I want to buy a terrace, budget 100 million", "2348099990004")
    b = block(w)
    assert "MATCHES (at least " in b and "AT LEAST " in b and "never quote a total" in b


def test_an_area_name_that_cannot_go_into_a_filter_safely_means_no_filter():
    assert area_filter(["kuje", "wuse 2"]) == ("location.ilike.*kuje*,city.ilike.*kuje*,title.ilike.*kuje*,"
                                               "location.ilike.*wuse*2*,city.ilike.*wuse*2*,title.ilike.*wuse*2*")
    for bad in (["kuje,status.eq.sold"], ["a(b)"], ["x.y"], ['"q"'], []):
        assert area_filter(bad) is None
