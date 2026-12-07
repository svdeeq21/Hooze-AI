"""Conversational intelligence on a live listings inventory: hard requirements, partial matches stated honestly, contextual references,
live availability, and no invented or internal facts. The model is scripted (FakeLLM); everything asserted here is what CODE decides."""
import re

import pytest

from hooze.capabilities.listings import Inv, evaluate, parse_message, empty_req
from hooze.config_engine.presets import REAL_ESTATE_INVENTORY
from hooze.runtime.models import Action, Interpretation
from tests.conftest import CUSTOMER, make_world
from tests.portal_world import lagos_config, seed_portal


@pytest.fixture
async def lagos():
    w = await make_world(lagos_config(), tenant_name="lagos-homes")
    w.seed = await seed_portal(w)
    send = w.send
    async def paced(text, *a, **k):            # a real customer types; keep the test clear of the 8-replies-a-minute safety limit
        w.clock.advance(seconds=40)
        return await send(text, *a, **k)
    w.send = paced
    return w


def system(w) -> str:
    return w.llm.calls[-1]["system"]


def ref_of(text: str, title: str) -> str:
    m = re.search(r"\[(L\d+)\] " + re.escape(title), text)
    assert m, f"{title!r} not in the search block"
    return m.group(1)


def search_block(text: str) -> str:
    return text.split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0]


def matches_part(text: str) -> str:
    """The MATCHES list only (the 'last options shown' / 'being discussed' blocks after it are not search results)."""
    block = search_block(text)
    return block.split("LAST OPTIONS SHOWN", 1)[0].split("BEING DISCUSSED", 1)[0]


async def test_hard_requirements_exact_vs_close_and_never_the_wrong_category(lagos):
    w = lagos
    w.llm.say("Here's what I found.")
    await w.send("Hi, I want to rent a 3 bedroom flat in Lekki, my budget is 5m")
    s = search_block(system(w))
    assert "CUSTOMER WANTS: rent · flat · at least 3 bedrooms · in Lekki · up to ₦5,000,000" in s
    assert "3-Bed Flat, Admiralty Road" in s and "EXACT MATCH" in s.split("3-Bed Flat, Admiralty Road")[1].split("\n")[0]
    # a SALE in Lekki is never offered to a renter (HZ-004); a reserved one is not offered at all; Ikoyi at ₦15m is far over budget
    for absent in ("4-Bed Detached Duplex, Lekki Phase 1", "3-Bed Flat, Chevron Drive", "3-Bed Penthouse, Bourdillon"):
        assert absent not in s
    # the nearby Ajah terrace is offered as CLOSE, with the exact difference spelled out by code
    line = next(l for l in s.splitlines() if "3-Bed Terrace, Abraham Adesanya" in l)
    assert "CLOSE, NOT EXACT" in line and "close to Lekki rather than in it" in line and "it's a terrace, not a flat" in line
    # what was understood is also in the qualification slots, so nothing is asked twice
    slots = w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["slots"]
    assert slots["budget"] == 5_000_000 and slots["location"] == "Lekki" and slots["purpose"] == "rent"


async def test_no_exact_match_is_said_plainly_with_close_options_and_their_differences(lagos):
    w = lagos
    w.llm.say("ok")
    await w.send("I need a 3 bedroom flat for rent in Yaba under 3m")
    s = search_block(system(w))
    assert "MATCHES (0 exact" in s
    line = next(l for l in s.splitlines() if "2-Bed Flat, Alagomeji" in l)
    assert "CLOSE, NOT EXACT" in line and "2 bedrooms (asked for 3+)" in line
    assert "A CLOSE one is never 'a match'" in system(w)


async def test_close_option_called_a_perfect_match_is_corrected_by_code(lagos):
    w = lagos
    w.llm.say("Great news! The 2-Bed Flat, Alagomeji is a perfect match for you. It's in Yaba at ₦2.2m a year.")
    await w.send("I need a 3 bedroom flat for rent in Yaba under 3m")
    reply = w.last_reply()
    assert "perfect match" not in reply.lower() and "Yaba" in reply


async def test_contextual_references_second_one_price_parking_instalments_inspection(lagos):
    w = lagos
    w.llm.say("I have two good options: 3-Bed Flat, Admiralty Road in Lekki Phase 1, and 3-Bed Terrace, Abraham Adesanya in Ajah. Want to see either?")
    await w.send("Looking to rent a 3 bed in Lekki, budget 5m")
    # "Show me the second one" -> the Ajah terrace (second in the order the customer saw them), shared with its card
    def share_second(sys_text, prompt):
        assert "BEING DISCUSSED NOW: [" in sys_text and "3-Bed Terrace, Abraham Adesanya" in sys_text.split("BEING DISCUSSED NOW")[1]
        return Interpretation(reply="Here it is!", actions=[Action(function="share_listing", args={"ref": ref_of(sys_text, "3-Bed Terrace, Abraham Adesanya")})])
    w.llm.script.append(share_second)
    await w.send("Show me the second one")
    card = next(t for t in w.replies() if t.startswith("*3-Bed Terrace, Abraham Adesanya*"))
    assert "₦3,800,000/year" in card and "Note: not an exact match" in card and "close to Lekki" in card
    assert ("https://cdn.test/aj-310-1.jpg") in [u for (_, u, _) in w.adapter.media]
    # "How much is that?" -> the same record, its price on file
    w.llm.say("It's ₦3.8m a year.")
    await w.send("How much is that?")
    focus = system(w).split("BEING DISCUSSED NOW:")[1]
    assert focus.lstrip().startswith("[") and "3-Bed Terrace, Abraham Adesanya — ₦3,800,000/year" in focus
    # "Does it have parking?" -> the value on file, never a guess
    w.llm.say("Yes, parking for 3 cars.")
    await w.send("Does it have parking?")
    assert "They asked about Parking: on file = 3 cars." in system(w)
    # "Can I pay in instalments?" -> the payment-plan attribute
    w.llm.say("Quarterly payments are accepted.")
    await w.send("Can I pay in instalments?")
    assert "They asked about Payment plan: on file = Quarterly accepted." in system(w)
    # "Can I inspect it tomorrow?" -> a booking LINKED to that property, even though the model gave no subject
    w.llm.say("", ("request_booking", {"preferred_time": "tomorrow 11am"}))
    await w.send("Can I inspect it tomorrow at 11am?")
    b = w.db.rows("bookings")[-1]
    assert b["listing_id"] == w.seed["listings"]["AJ-310"]["id"] and b["subject"] == "3-Bed Terrace, Abraham Adesanya"
    assert "inspection request" in w.last_reply() and "request request" not in w.last_reply()


async def test_bigger_and_somewhere_else_and_forget_the_first(lagos):
    w = lagos
    w.llm.say("Options: 3-Bed Flat, Admiralty Road and 3-Bed Terrace, Abraham Adesanya.")
    await w.send("I want to rent a 3 bedroom in Lekki, budget 5m")
    w.llm.say("ok")
    await w.send("Actually, I want something bigger")
    assert "at least 4 bedrooms" in system(w)
    m = matches_part(system(w))
    assert "4-Bed Semi-Detached Duplex, Sangotedo" in m
    assert "3 bedrooms (asked for 4+)" in next(l for l in m.splitlines() if "3-Bed Flat, Admiralty Road" in l)     # now only a CLOSE option
    w.llm.say("ok")
    await w.send("What about somewhere around Ajah?")
    assert "in Ajah" in system(w).split("CUSTOMER WANTS:")[1].split("\n")[0]
    # back to 3 bedrooms, then reject the first option shown
    w.llm.say("Options: 3-Bed Flat, Admiralty Road and 3-Bed Terrace, Abraham Adesanya.")
    await w.send("Let's go back to 3 bedrooms in Lekki or Ajah")
    w.llm.say("Sure.")
    await w.send("Forget the first property")
    mem = w.db.rows("contacts", phone=CUSTOMER)[0]["attributes"]["listing_mem"]
    assert w.seed["listings"]["LK-301"]["id"] in mem["rejected"]
    w.llm.say("ok")
    await w.send("Any other 3 bed options in Lekki?")
    assert "3-Bed Flat, Admiralty Road" not in matches_part(system(w))


async def test_availability_changes_apply_on_the_next_message(lagos):
    w = lagos
    w.llm.say("You'll like 3-Bed Flat, Admiralty Road.")
    await w.send("rent, 3 bed flat in Lekki Phase 1, 5m budget")
    await w.tdb.table("listings").update({"status": "rented"}).eq("ref", "LK-301").execute()      # the agent marks it rented in the portal
    w.llm.say("ok")
    await w.send("Is it still available?")
    s = search_block(system(w))
    assert "NO LONGER AVAILABLE (rented)" in s                                   # the customer is told...
    assert "3-Bed Flat, Admiralty Road" not in matches_part(system(w))         # ...and it is no longer offered
    # and a share/booking attempt for it is refused by code
    def share_rented(sys_text, prompt):
        return Interpretation(reply="Here it is", actions=[Action(function="share_listing", args={"ref": ref_of(sys_text, "3-Bed Flat, Admiralty Road")})])
    w.llm.script.append(share_rented)
    await w.send("Send me the photos of it")
    assert "has just come off the market (rented)" in w.last_reply()


async def test_internal_notes_and_staff_only_attributes_never_reach_the_model_or_the_customer(lagos):
    w = lagos
    def share(sys_text, prompt):
        return Interpretation(reply="Here you go", actions=[Action(function="share_listing", args={"ref": ref_of(sys_text, "3-Bed Flat, Admiralty Road")})])
    w.llm.say("ok")
    await w.send("rent 3 bed flat Lekki 5m")
    w.llm.script.append(share)
    await w.send("Send the details of the Admiralty Road one")
    everything = "\n".join(c["system"] for c in w.llm.calls) + "\n".join(w.replies())
    for secret in ("Landlord", "0803 000 0000", "Commission", "10%)"):
        assert secret not in everything


def test_area_is_matched_by_whole_words_not_substrings():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(exclude={"source"}), "NGN")
    req = {**empty_req(), "locations": ["port harcourt"]}
    airport = {"id": "x", "status": "available", "title": "4 bed near the airport", "location": "Airport Road", "city": "Abuja", "attributes": {}}
    assert evaluate(airport, req, inv).level == "none"


def test_parser_reads_requirements_and_ignores_questions_about_a_record():
    inv = Inv.from_config(REAL_ESTATE_INVENTORY.model_dump(exclude={"source"}), "NGN")
    vocab = {"lekki", "ajah", "ikoyi", "lekki phase 1"}
    req = empty_req()
    parse_message("I want to buy a three-bedroom duplex in Lekki Phase 1, budget ₦150 million, must have a pool", inv, vocab, req)
    assert req["category"] == "sale" and req["item_types"] == ["duplex"] and req["attrs"]["bedrooms"]["value"] == 3
    assert req["locations"] == ["lekki phase 1"] and req["max_price_minor"] == 150_000_000_00 and "feature:pool" in req["must"]
    before = dict(req)
    p = parse_message("Is it close to Ikoyi?", inv, vocab, req)
    assert req["locations"] == before["locations"] and p.about_focus
    p = parse_message("This is the first time I'm buying", inv, vocab, req)
    assert p.ordinal is None
    p = parse_message("let me know", inv, vocab, req)
    assert req["category"] == "sale"                      # "let" is not "to let"
