"""Replays what went wrong in the demo testers' chats (Nov 20 - Dec 10, 2026), on a FICTIONAL agency set up the way the demo agencies were:
properties typed into the configuration (snake_case details, rent or sale written as free text), no listings table.

What the testers met: a renter shown a flat for sale; a ₦300m buyer told "we don't have a terrace" without hearing about the ₦250m duplex
we did have; "let me explore nearby areas" / "I can forward your request to source options" when the full list was right there; a hand-off
(and a paused assistant) for "wants photos" or "nothing in budget"; the same question three times after "why are you asking me twice";
"no, I want to start over" keeping the old area; a plain "Hello" days later answered with the last property pitch; "Any one. Im open to
any" rejected; prices cut off the record ("it doesn't list a price"); an FAQ sent as a property card.

What a good agent does instead (the product owner's brief): take charge when nothing fits ("we don't have that, let me walk you through the
closest we have"), ask "is this for you, or for a client?" on a specific ask, be efficient with a broker and consultative with someone
buying for themselves, and never let the chat drift. Everything asserted here is what CODE does or tells the model; the model is scripted.
"""
import re

import pytest

from hooze.capabilities import consult
from hooze.capabilities.knowledge import render_card
from hooze.config_engine.compiler import compile_config
from hooze.config_engine.offerings_inventory import offerings_listings_caps
from hooze.config_engine.schema import (FAQ, BookingCfg, BusinessConfig, Communication, Handoff, Identity, Integrations, Inventory, Offering,
                                        Restrictions, SalesProcess, Slot)
from hooze.capabilities.qualification import coerce_slot
from tests.conftest import CUSTOMER, STAFF, make_world

M = 1_000_000_00          # ₦1m in kobo


def agency(**over) -> BusinessConfig:
    offers = [
        Offering(name="5 Bedroom Detached Duplex with Pool", description="Luxury 5-bedroom detached duplex with a private pool and two boys' quarters.",
                 price_minor=1_200 * M, category="Luxury Properties for Sale", url="https://agency.example.test/p/1001", media=["https://cdn.example.test/1001-1.jpg"],
                 details={"location": "Lekki Phase 1, Lekki, Lagos", "property_type": "Detached Duplex", "transaction_type": "For Sale", "bedrooms": "5",
                          "bathrooms": "5", "title": "Governor's Consent", "swimming_pool": "Yes", "boys_quarters": "2", "property_reference": "1001",
                          "commission": "5%"}),
        Offering(name="4 Bedroom Terraced Duplex", description="Furnished 4-bedroom terraced duplex with solar power.", price_minor=18 * M,
                 price_note="₦18,000,000 per annum. For rent.", category="Houses for Rent",
                 details={"location": "Surulere, Lagos", "property_type": "Terraced Duplex", "transaction_type": "For Rent", "bedrooms": "4", "property_reference": "1002"}),
        Offering(name="5 Bedroom Detached Duplex, Ajah", description="5-bedroom detached duplex with a pool in a gated estate.", price_minor=250 * M,
                 category="Luxury Properties for Sale", details={"location": "Ajah, Lagos", "property_type": "Detached Duplex", "transaction_type": "For Sale",
                                                                 "bedrooms": "5", "property_reference": "1003"}),
        Offering(name="1 Bedroom Serviced Apartment", description="Serviced 1-bedroom apartment.", price_minor=8 * M,
                 price_note="₦8,000,000 per annum. Service charge ₦2,000,000 and diesel advance ₦1,000,000 are additional.", category="Luxury Properties and Rentals",
                 details={"location": "Victoria Island, Lagos", "property_type": "Flat / Apartment", "bedrooms": "1", "service_charge": "₦2,000,000",
                          "reference": "1004"}),
        Offering(name="3 Bedroom Flat", description="Spacious 3-bedroom flat.", price_minor=135 * M, category="Apartments for Sale",
                 details={"location": "Sawmill, Gbagada, Lagos", "property_type": "Flat / Apartment", "transaction": "For Sale", "bedrooms": "3",
                          "title": "Not specified", "reference": "1005"}),
        Offering(name="Furnished 2 Bedroom Apartment", description="Fully furnished 2-bedroom apartment.", price_minor=12 * M,
                 category="Furnished Properties and Rentals", details={"location": "Osapa, Lekki, Lagos", "property_type": "Flat / Apartment", "bedrooms": "2",
                                                                       "reference": "1006"}),
        Offering(name="4 Bedroom Maisonette", description="4-bedroom maisonette with lift and pool.", price_minor=50 * M, category="Luxury Properties and Rentals",
                 details={"location": "Ikoyi, Lagos", "property_type": "Maisonette", "bedrooms": "4", "swimming_pool": "Yes", "reference": "1007"}),
    ]
    bc = BusinessConfig(
        identity=Identity(name="Adeola & Partners Realty", industry="Real Estate"), offerings=offers,
        faqs=[FAQ(question="Which locations do you cover?", answer="Lagos: Lekki, Ikoyi, Victoria Island, Ajah, Surulere and Gbagada.")],
        qualification_slots=[Slot(name="property_interest", type="text", ask="Which property or type of property are you interested in?"),
                             Slot(name="transaction_type", type="enum", values=["Buying", "Renting", "Short-let", "Investment"]),
                             Slot(name="budget", type="money", ask="What is your budget?"), Slot(name="preferred_location", type="text"),
                             Slot(name="bedroom_requirement", type="number", ask="How many bedrooms do you need?")],
        sales_process=SalesProcess(goal="consult_and_book"), booking=BookingCfg(enabled=True, subject_label="inspection"),
        handoff=Handoff(contact_name="the Adeola & Partners team", staff_phones=[STAFF]),
        communication=Communication(greeting="Welcome to Adeola & Partners Realty. Are you looking to buy, rent or explore a short-let property?"),
        restrictions=Restrictions(), integrations=Integrations(channel_connected=True))
    for k, v in over.items():
        setattr(bc, k, v)
    return bc


@pytest.fixture
async def w():
    world = await make_world(agency(), tenant_name="adeola")
    send = world.send
    async def paced(text, *a, **k):
        world.clock.advance(seconds=40)                  # 8 replies a minute is the per-chat limit
        return await send(text, *a, **k)
    world.send = paced
    return world


def system(w) -> str:
    return w.llm.calls[-1]["system"]


def search(w) -> str:
    return system(w).split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0]


def options(w) -> list[str]:
    return [l for l in search(w).splitlines() if re.match(r"\s*\[L\d+\]", l)]


def ref_of(w, title: str) -> str:
    return re.search(r"\[(L\d+)\] " + re.escape(title), search(w)).group(1)


# ── one search engine for every property client, typed into the configuration or not ──────────────────────────────────────────────
def test_configured_properties_are_read_like_listings_rent_or_sale_type_area_size():
    caps = offerings_listings_caps(agency())
    by_ref = {i["ref"]: i for i in caps["items"]}
    assert caps["source"] == "offerings" and len(by_ref) == 7
    assert [by_ref[r]["category"] for r in ("1001", "1002", "1003", "1004", "1005", "1006", "1007")] == ["sale", "rent", "sale", "rent", "sale", "rent", "rent"]
    assert by_ref["1002"]["price_period"] == "year" and by_ref["1003"]["price_period"] is None
    assert by_ref["1007"]["item_type"] == "maisonette" and by_ref["1004"]["item_type"] == "flat" and by_ref["1001"]["location"] == "Lekki Phase 1, Lekki, Lagos"
    one = by_ref["1001"]
    assert one["attributes"]["bedrooms"] == "5" and one["attributes"]["title_document"] == "Governor's Consent"     # a land title, not the name
    assert {"pool", "bq"} <= set(one["features"]) and one["title"] == "5 Bedroom Detached Duplex with Pool"
    assert "commission" not in str(one).lower()                                                     # staff-only details never get in
    assert any("Service charge ₦2,000,000 and diesel advance" in f for f in by_ref["1004"]["facts"])  # the extra charges are kept, word for word


def test_the_property_search_is_chosen_by_the_data_never_by_the_industry_and_can_be_turned_off():
    caps = compile_config(agency()).runtime.capabilities
    assert list(caps)[0] == "listings" and caps["knowledge"]["skip_kinds"] == ["offering"]
    relabelled = agency(identity=Identity(name="Adeola & Partners Realty", industry="hospitality"))
    assert "listings" in compile_config(relabelled).runtime.capabilities                     # the industry label changes nothing
    services = agency(offerings=[Offering(name="Teeth whitening", price_minor=50_000_00), Offering(name="Braces consultation", price_minor=20_000_00)])
    assert "listings" not in compile_config(services).runtime.capabilities                   # not properties: the record search, as before
    off = agency(inventory=Inventory(match_offerings=False))
    assert "listings" not in compile_config(off).runtime.capabilities


async def test_a_client_activated_before_this_gets_the_property_search_without_re_activating(w):
    row = w.db.rows("tenant_configs")[0]
    row["compiled"]["capabilities"].pop("listings")                    # what is stored for a configuration activated before Dec 2026
    row["compiled"]["capabilities"]["knowledge"].pop("skip_kinds")
    w.configs.invalidate(w.tid)
    w.llm.say("ok")
    await w.send("I want to rent a 2 bedroom flat in Lekki")
    assert "PROPERTY SEARCH" in system(w) and "Furnished 2 Bedroom Apartment" in search(w)
    assert "[K1] Furnished 2 Bedroom Apartment" not in system(w)                                  # the properties are not offered twice
    from hooze.api.portal import _branding
    assert _branding(await w.configs.load_active(w.tid))["inventory_source"] == "config"          # the portal still manages them in the configuration


# ── rent never shown a sale; nothing fits → the closest REAL options, named ───────────────────────────────────────────────────────
async def test_a_renter_is_never_shown_a_property_for_sale(w):
    w.llm.say("ok")
    await w.send("I want to rent a 3 bedroom apartment in Lekki, budget 15 million")
    assert options(w) and all("for rent" in l and "for sale" not in l for l in options(w))


async def test_nothing_fits_the_assistant_takes_charge_with_the_closest_real_options(w):
    w.llm.say("ok")
    await w.send("It's for my client. I want to buy a 4 bedroom terrace in Surulere, budget 300 million")
    s = search(w)
    assert "MATCHES: none exact" in s and "CLOSEST WE HAVE" in s
    first = options(w)[0]
    assert "5 Bedroom Detached Duplex, Ajah" in first and "₦250,000,000" in first           # the duplex the Dec 4 tester never heard about
    assert all("for rent" not in l for l in options(w))                                      # the Surulere RENTAL is no option for a buyer
    assert "let me walk you through the closest we have" in s and "NEVER offer to search, look around, check other or surrounding areas" in s


async def test_a_budget_below_everything_hears_the_real_lowest_price(w):
    w.llm.say("ok")
    await w.send("For my client: rent a flat in Victoria Island for 3 million")
    assert ("BUDGET BELOW EVERYTHING: the lowest-priced flat for rent we have (in any area: another area won't be cheaper) is ₦8m/year "
            "(1 Bedroom Serviced Apartment).") in search(w)


async def test_what_do_you_have_gets_every_property_by_name(w):
    w.llm.say("Here's everything we have")
    await w.send("what properties do you have?")
    s = search(w)
    assert "INVENTORY AT A GLANCE (7 available)" in s and "ALL OF THEM:" in s and "PRESENT NOW" in s
    for title in ("4 Bedroom Maisonette", "3 Bedroom Flat", "1 Bedroom Serviced Apartment"):
        assert title in s


# ── "is this for you, or for a client?" ─────────────────────────────────────────────────────────────────────────────────────────
async def test_a_specific_ask_gets_who_is_it_for_first_then_broker_or_consultant(w):
    w.llm.say("Is this for you, or are you looking on behalf of a client?")
    await w.send("I'm looking for a 4 bedroom terrace in Surulere to buy, budget 300m")
    s = search(w)
    assert "WHO IS IT FOR — not known" in s and "WHEN YOU PRESENT (NOT in this message" in s
    assert "NOT ASKED YET" in system(w)                                     # the configured questions wait
    w.llm.say("Great, here are the closest options for your client.")
    await w.send("It's for my client")
    s = search(w)
    assert "FOR A CLIENT" in s and "WHO IS IT FOR" not in s
    # someone buying for themselves: calm, why they need it, then recommend for THAT need
    w.llm.say("Is this for you, or are you looking on behalf of a client?")
    await w.send("I need a 4 bedroom terrace in Surulere to buy, 300m budget", "2348011112222")
    w.llm.say("Lovely. Who will be living there with you?")
    await w.send("it's for me", "2348011112222")
    assert "FOR THEMSELVES — be a calm, reassuring consultant" in search(w)
    w.llm.say("ok")
    await w.send("My family is relocating from Abuja, we have three kids in school around Surulere", "2348011112222")
    s = search(w)
    assert "RECOMMEND for their need" in s and "relocating from Abuja" in s
    assert "WHO IS IT FOR" not in s                                         # asked once, answered, never again


def test_who_it_is_for_and_why_are_read_from_the_customers_words():
    assert consult.who_for_in("I'm an agent, my client wants a 3 bed") == "client"
    assert consult.who_for_in("for my boss") == "client" and consult.who_for_in("it's for me and my family") == "self"
    assert consult.who_for_in("3 bed in Lekki") is None
    assert consult.purpose_in("3 bed please. We're relocating to Lagos for work.") == "We're relocating to Lagos for work."
    assert consult.pushback_in("why are you asking me twice") and consult.pushback_in("just show me what you have")
    assert not consult.pushback_in("I want a 3 bedroom flat")


async def test_pushback_means_show_now_and_ask_nothing_first(w):
    w.llm.say("Which area would you prefer?")
    await w.send("For my client, I need a flat to rent")
    w.llm.say("And your budget?")
    await w.send("anywhere in Lagos")
    w.llm.say("ok")
    await w.send("Why are you asking me so many questions? Just show me what you have")
    s = search(w)
    assert "PRESENT NOW" in s and "Ask NOTHING before showing" in s and "NOT ASKED YET" in system(w)


# ── no narration, no needless hand-off ──────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("narration", [
    "We don't have a terrace for sale listed at the moment, but I can forward your request to find suitable options in Surulere.",
    "I can look for 4-bedroom homes in Surulere, or explore nearby areas within your budget.",
    "Would you like us to forward your requirements to our team to source suitable options?",
])
async def test_narrated_searches_are_removed_and_replaced_by_the_real_options(w, narration):
    w.llm.say(narration)
    await w.send("For my client: I want to buy a 4 bedroom terrace in Surulere, budget 300m")
    reply = w.last_reply()
    assert not re.search(r"forward|explore nearby|look for|source", reply, re.I)
    assert "5 Bedroom Detached Duplex, Ajah" in reply and "₦250,000,000" in reply                  # the walk-through, written by code


async def test_internal_wording_never_reaches_the_customer(w):
    w.llm.say("We don't have public listings in Ikoyi under ₦10m right now.")
    await w.send("For my client: rent in Ikoyi under 10 million")
    assert "public listings" not in w.last_reply() and "listings in Ikoyi" in w.last_reply()


async def test_a_hand_off_for_something_the_assistant_can_do_becomes_a_note_and_the_chat_carries_on(w):
    w.llm.say("I'll forward your request to our team, who will reach out to you shortly.",
              ("request_human", {"reason": "Customer wants to proceed with finding a 4-bedroom bungalow within ₦4 million in nearby areas"}))
    await w.send("For my client: a 4 bedroom bungalow to buy for 4 million")
    contact = w.db.rows("contacts", phone=CUSTOMER)[0]
    assert not contact["ai_paused"] and "HANDOFF_DOWNGRADED" in w.sink.names() and "ESCALATED" not in w.sink.names()
    assert any(t.startswith("📝") and "still handling this chat" in t for t in w.replies(STAFF))         # the team still hears about it
    assert not re.search(r"forward|reach out", w.last_reply(), re.I)
    # asking for a person is always honoured
    await w.send("Can I speak to a human please")
    assert w.db.rows("contacts", phone=CUSTOMER)[0]["ai_paused"]


async def test_team_notes_are_capped_and_never_repeated(w):
    for i in range(5):
        w.llm.say("Noted.", ("note_for_team", {"note": "Client wants a 4-bed bungalow under ₦4m" if i < 2 else f"Note {i}"}))
        await w.send(f"message {i}")
    notes = [m for m in w.db.rows("messages") if (m.get("meta") or {}).get("kind") == "team_note"]
    assert len(notes) == 3 and len({n["content"] for n in notes}) == 3


# ── leading the chat: no repeated question, no apology loop, start over, returning hello ──────────────────────────────────────────
async def test_the_same_question_is_never_asked_twice_in_a_row(w):
    w.llm.say("Sure. How many bedrooms do you need?")
    await w.send("I want to rent a flat")
    w.llm.say("Okay, noted. How many bedrooms do you need?")
    await w.send("why are you asking me twice")
    assert "How many bedrooms" not in w.last_reply() and "REPLY_REPEAT_REMOVED" in w.sink.names()


async def test_one_apology_is_polite_a_second_in_a_row_is_removed(w):
    w.llm.say("Sorry about that. Which area works for you?")
    await w.send("you are too eager")
    w.llm.say("I apologise for the confusion. The furnished 2-bedroom in Osapa is ₦12m a year.")
    await w.send("I said Lekki")
    assert "apologise" not in w.last_reply().lower() and "Osapa" in w.last_reply()


async def test_start_over_forgets_the_old_search_but_not_who_it_is_for(w):
    w.llm.say("ok", ("record_slots", {"slots": {"preferred_location": "Lekki", "budget": "15m"}}))
    await w.send("For my client: rent a flat in Lekki, budget 15m")
    w.llm.say("Of course. What are you looking for now?")
    await w.send("no I want to start over")
    s = search(w)
    assert "THEY STARTED OVER" in s and "CUSTOMER WANTS: nothing specific yet" in s and "in Lekki" not in s.split("CUSTOMER WANTS:")[1].split("\n")[0]
    slots = w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"].get("slots") or {}
    assert "preferred_location" not in slots and "budget" not in slots
    assert w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["listing_mem"]["who"] == "client"


async def test_a_hello_days_later_is_greeted_back_never_pitched(w):
    w.llm.say("The furnished 2-bedroom in Osapa is ₦12m a year.")
    await w.send("For my client: rent a 2 bedroom in Lekki")
    ref = ref_of(w, "Furnished 2 Bedroom Apartment")
    w.clock.advance(days=3)
    w.llm.say("Welcome back! Here it is again.", ("share_listing", {"ref": ref}))
    await w.send("Hello")
    assert "they're BACK after about 3 day(s), and this is only a hello" in w.llm.calls[-1]["prompt"]
    assert not [m for m in w.db.rows("messages") if (m.get("meta") or {}).get("kind") == "listing_card"]        # no card on a hello


def test_any_said_in_other_words_is_an_answer():
    spec = {"name": "preferred_location", "type": "text"}
    assert coerce_slot(spec, "Any one. Im open to any") == (True, "any") and coerce_slot(spec, "anywhere is fine") == (True, "any")
    assert coerce_slot(spec, "Lekki or any area close")[1] != "any"                 # a real answer that mentions "any" stays a real answer


# ── cards, prices, FAQs ────────────────────────────────────────────────────────────────────────────────────────────────────────
async def test_the_card_carries_the_records_facts_and_is_not_re_sent_unasked_within_a_day(w):
    w.llm.say("Here it is.", ("share_listing", {"ref": "L1"}))
    await w.send("For my client: buy a 5 bedroom duplex in Lekki Phase 1, budget 1.5 billion")
    card = next(t for t in w.replies() if t.startswith("*5 Bedroom Detached Duplex with Pool*"))
    assert "For sale" in card and "💰 ₦1,200,000,000" in card and "Title: Governor's Consent" in card and "Ref: 1001" in card
    assert "commission" not in card.lower()
    n = len(w.adapter.media)
    w.llm.say("Here are the details again!", ("share_listing", {"ref": "L1"}))
    await w.send("ok nice")
    assert len([t for t in w.replies() if t.startswith("*5 Bedroom Detached Duplex with Pool*")]) == 1 and len(w.adapter.media) == n
    w.llm.say("Here you go.", ("share_listing", {"ref": "L1"}))
    await w.send("Can I see inside the house?")                                    # asked to see it: sent again
    assert len([t for t in w.replies() if t.startswith("*5 Bedroom Detached Duplex with Pool*")]) == 2


async def test_an_inspection_of_a_configured_property_is_booked_by_its_title(w):
    w.llm.say("Here it is.", ("share_listing", {"ref": "L1"}))
    await w.send("For my client: buy a 5 bedroom duplex in Lekki Phase 1, budget 1.5 billion")
    w.llm.say("Booked.", ("request_booking", {"preferred_time": "Saturday at 11am"}))
    await w.send("Can we inspect it on Saturday at 11am?")
    b = w.db.rows("bookings")[0]
    assert b["subject"] == "5 Bedroom Detached Duplex with Pool" and not b.get("listing_id")       # no listings-table row to link


async def test_an_faq_is_answered_never_sent_as_a_card(kb_world):
    w = kb_world
    await w.send("Do you offer payment plans?")
    faq_ref = re.search(r"\[(K\d+)\] Do you offer payment plans\?", w.llm.calls[-1]["system"]).group(1)
    assert "(FAQ: answer from it in your own words; never share it as a card)" in w.llm.calls[-1]["system"]
    w.llm.say("Here you go.", ("share_item", {"ref": faq_ref}))
    await w.send("Do you offer payment plans? send details")
    assert not any(t.startswith("*Do you offer payment plans") for t in w.replies())


async def test_the_price_comes_first_in_a_record_so_it_is_never_cut_off():
    long = "Spacious, bright and well finished. " * 30
    from tests.conftest import knowledge_config
    bc = knowledge_config(offerings=[Offering(name="Banana Island Penthouse", description=long, price_minor=2_000 * M,
                                              details={"location": "Banana Island", "features": "pool, gym, cinema, " * 10})])
    w = await make_world(bc)
    w.llm.embed_fail = True                     # found by keyword (the test embedding can't score a record this long); same record text either way
    await w.send("Tell me about the Banana Island Penthouse")
    line = next(l for l in w.llm.calls[-1]["system"].splitlines() if "Banana Island Penthouse" in l and l.startswith("[K"))
    assert "Price: ₦2,000,000,000." in line[:120]


def test_a_detail_named_title_never_replaces_the_cards_heading():
    item = {"title": "3 Bedroom Flat", "data": {"title": "Governor's Consent", "price": "₦135,000,000"}}
    fields = [{"field": "title", "fmt": "*{v}*"}, {"field": "price", "fmt": "💰 {v}"}, {"field": "title", "fmt": "Title: {v}"}]
    assert render_card(item, fields).splitlines() == ["*3 Bedroom Flat*", "💰 ₦135,000,000", "Title: Governor's Consent"]


async def test_a_number_re_set_up_for_another_business_forgets_the_property_search(w):
    w.llm.say("ok")
    await w.send("For my client: rent a flat in Lekki, budget 15m")
    assert w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["listing_req"]["locations"]
    w.db.rows("tenant_configs")[0]["compiled"]["persona"]["business_name"] = "Bright Smile Dental"
    w.configs.invalidate(w.tid)
    w.llm.say("Hello!")
    await w.send("hello")
    attrs = w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]
    assert not (attrs.get("listing_req") or {}).get("locations")


async def test_moving_configured_properties_into_the_listings_table_keeps_what_the_search_reads():
    from tests.test_api import PLATFORM, client, container
    w = await make_world(agency(), tenant_name="adeola-move")
    async with client(container(w)) as http:
        r = await http.post(f"/v1/platform/tenants/{w.tid}/listings/enable", json={}, headers={"x-api-key": PLATFORM})
        assert r.status_code == 200 and r.json()["imported"] == 7
        rows = {l["title"]: l for l in w.db.rows("listings")}
        terrace = rows["4 Bedroom Terraced Duplex"]
        assert (terrace["category"], terrace["item_type"], terrace["price_period"], terrace["location"]) == ("rent", "terrace", "year", "Surulere, Lagos")
        pool = rows["5 Bedroom Detached Duplex with Pool"]
        assert pool["attributes"]["bedrooms"] == "5" and "pool" in pool["features"] and "commission: 5%" in pool["internal_notes"]
        assert "commission" not in pool["description"].lower()
        again = await http.post(f"/v1/platform/tenants/{w.tid}/listings/enable", json={}, headers={"x-api-key": PLATFORM})
        assert again.json()["imported"] == 0 and again.json()["skipped"] == 7                      # safe to run twice
    cfg = await w.configs.load_active(w.tid)
    assert cfg.capabilities["listings"].get("source") != "offerings"                                  # now the live listings table


# ── found by the live-model check (Dec 11, 2026): the real model on the chats above ─────────────────────────────────────────────
def test_removing_a_repeated_question_keeps_the_list_a_list():
    from hooze.runtime import guards
    reply = "No bungalow at ₦4m.\n\n• *A* – ₦1.2bn – a duplex.\n• *B* – ₦250m – a duplex.\n\nWhich of these would you like to explore further? 😊"
    assert guards.without(reply, ["Which of these would you like to explore further?"]) == "No bungalow at ₦4m.\n\n• *A* – ₦1.2bn – a duplex.\n• *B* – ₦250m – a duplex. 😊"
    history = [{"sender_type": "bot", "content": "• *A*\n• *B*\nWhich of these would you like to explore further?"}]
    assert guards.repeated_questions("• *A* – ₦1.2bn\nWhich of these would you like to explore further?", history) == ["Which of these would you like to explore further?"]


async def test_far_over_budget_the_cheapest_comes_first_and_the_floor_names_the_right_kind(w):
    w.llm.say("ok")
    await w.send("For my client: buy a 4 bedroom bungalow for 4 million")
    first = options(w)[0]
    assert "3 Bedroom Flat" in first and "about 34 times the ₦4m budget" in first and "%" not in first.split("CLOSE, NOT EXACT", 1)[1].split("Facts:")[0]
    assert ("BUDGET BELOW EVERYTHING: we have no bungalow for sale at all. The lowest-priced property for sale we have is ₦135m (3 Bedroom Flat, a flat)."
            in search(w))


async def test_too_expensive_keeps_the_budget_they_gave_when_nothing_shown_was_within_it(w):
    w.llm.say("We don't have a flat in Victoria Island at ₦3m. The closest: *1 Bedroom Serviced Apartment*, ₦8m a year.")
    await w.send("For my client: rent a flat in Victoria Island for 3 million")
    w.llm.say("ok")
    await w.send("That's too expensive. Nothing cheaper?")
    assert "up to ₦3,000,000" in search(w) and "budget lowered" not in search(w)


async def test_the_agencys_price_note_sits_right_next_to_the_price(w):
    w.llm.say("ok")
    await w.send("For my client: rent a flat in Victoria Island for 10 million")
    line = next(l for l in options(w) if "1 Bedroom Serviced Apartment" in l)
    assert ('₦8,000,000/year (the agency\'s price note, word for word: "₦8,000,000 per annum. Service charge ₦2,000,000 and diesel advance '
            '₦1,000,000 are additional")') in line and ".." not in line


async def test_the_same_options_are_not_listed_again_and_again(w):
    w.llm.say("No bungalow, but the closest: *3 Bedroom Flat*, *5 Bedroom Detached Duplex, Ajah*, *5 Bedroom Detached Duplex with Pool*.")
    await w.send("For my client: buy a 4 bedroom bungalow for 4 million")
    w.llm.say("ok")
    await w.send("Can you find one around Lekki or nearby areas?")
    assert "ALREADY SHOWN: they saw every one of these options" in search(w)
    w.llm.say("ok")
    await w.send("Just show me what you have")                                       # asked to see them: shown again
    assert "ALREADY SHOWN" not in search(w)


async def test_photos_asked_for_and_none_on_file_is_said_plainly_and_the_team_is_told(w):
    w.llm.say("The closest is *5 Bedroom Detached Duplex, Ajah* at ₦250,000,000.")
    await w.send("For my client: buy a 4 bedroom terrace in Surulere, budget 300m")
    ref = ref_of(w, "5 Bedroom Detached Duplex, Ajah")
    w.llm.say("Sure, I'll send the details for the *5 Bedroom Detached Duplex, Ajah* – ₦250,000,000. 📄", ("share_listing", {"ref": ref}))
    await w.send("Send me pictures of the Ajah one")
    reply = w.last_reply()
    assert "I'll send" not in reply and "We don't have photos of *5 Bedroom Detached Duplex, Ajah* on file yet" in reply
    assert any("asked for photos of \"5 Bedroom Detached Duplex, Ajah\"" in t for t in w.replies(STAFF))
    assert not w.db.rows("contacts", phone=CUSTOMER)[0]["ai_paused"]


async def test_talk_about_the_records_becomes_a_promise_to_confirm(w):
    w.llm.say("The furnished 2-bedroom in Osapa is ₦12,000,000 a year. No other charges are listed.")
    await w.send("For my client: rent a 2 bedroom in Lekki. What does the price cover?")
    reply = w.last_reply()
    assert "listed" not in reply and reply.endswith("I'll confirm that with the team.") and "₦12,000,000" in reply


async def test_a_hello_days_later_that_still_pitched_is_rewritten_as_a_welcome_back(w):
    w.llm.say("We have nothing exact; the closest is *5 Bedroom Detached Duplex, Ajah*.")
    await w.send("For my client, a duplex to buy in Ikoyi")
    w.clock.advance(days=3)
    w.llm.say("Hi! Which duplex would you like to explore – the *5 Bedroom Detached Duplex with Pool* or the *5 Bedroom Detached Duplex, Ajah*?")
    await w.send("Hello")
    assert w.last_reply().endswith("Are you still looking for a duplex to buy in Ikoyi, or has anything changed?")
    assert w.last_reply().startswith("Welcome back")


async def test_requirements_given_as_plain_words_instead_of_lists_still_count(w):
    w.llm.say("Great!", ("update_requirements", {"category": "rent", "item_types": "flat", "locations": "Lekki", "attributes": {"bedrooms": 2}, "who_for": "self"}))
    await w.send("It's a flat I want")
    assert "LLM_BAD_TOOL_ARGS" not in w.sink.names()
    req = w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["listing_req"]
    assert req["locations"] == ["lekki"] and req["category"] == "rent"


async def test_the_missing_photos_line_goes_before_the_closing_question(w):
    w.llm.say("The closest is *5 Bedroom Detached Duplex, Ajah* at ₦250,000,000.")
    await w.send("For my client: buy a 4 bedroom terrace in Surulere, budget 300m")
    ref = ref_of(w, "5 Bedroom Detached Duplex, Ajah")
    w.llm.say("Here are the details for *5 Bedroom Detached Duplex, Ajah*. Would you like to arrange a viewing?", ("share_listing", {"ref": ref}))
    await w.send("Send me pictures of the Ajah one")
    assert w.last_reply().endswith("Everything else we have on it is above.\n\nWould you like to arrange a viewing?")


async def test_a_hello_after_the_assistant_took_the_chat_back_is_still_a_welcome_back(w):
    w.llm.say("We have nothing exact; the closest is *5 Bedroom Detached Duplex, Ajah*.")
    await w.send("For my client, a duplex to buy in Ikoyi")
    await w.send("Can I speak to a person?")                                  # handed over by code, no model call
    assert w.db.rows("contacts", phone=CUSTOMER)[0]["ai_paused"]
    w.clock.advance(days=3)                                                   # the team never answered: the assistant takes the chat back
    w.llm.say("Hi! The closest duplexes: *5 Bedroom Detached Duplex with Pool* and *5 Bedroom Detached Duplex, Ajah*. Your budget?")
    await w.send("Hello")
    assert "HANDOFF_AUTO_RESUMED" in w.sink.names()
    prompt = w.llm.calls[-1]["prompt"]
    assert "they're BACK after about 3 day(s)" in prompt and prompt.split("RECENT MESSAGES", 1)[1].split("LATEST MESSAGE", 1)[0].count("Customer: Hello") == 0
    assert w.last_reply().startswith("Welcome back") and "Pool" not in w.last_reply()


async def test_my_family_needs_more_space_is_a_reason_not_an_extra_bedroom(w):
    w.llm.say("Is this for you, or are you looking on behalf of a client?")
    await w.send("I want to buy a 4 bedroom bungalow for 4 million")
    w.llm.say("ok")
    await w.send("It's for me, my family needs more space")
    assert "at least 4 bedrooms" in search(w) and "5 bedrooms" not in search(w)
    w.llm.say("ok")
    await w.send("Actually something bigger")
    assert "at least 5 bedrooms" in search(w)


async def test_saying_we_have_no_exact_match_is_kept_only_a_claimed_match_is_removed(w):
    w.llm.say("We don't have an exact match for a flat in Victoria Island at ₦3m. The closest is *1 Bedroom Serviced Apartment*, ₦8m a year.")
    await w.send("For my client: rent a flat in Victoria Island for 3 million")
    assert w.last_reply().startswith("We don't have an exact match for a flat in Victoria Island")
    w.llm.say("The *1 Bedroom Serviced Apartment* is a perfect match for your client. Shall I send it?")
    await w.send("ok and in Victoria Island only")
    assert "perfect match" not in w.last_reply()
