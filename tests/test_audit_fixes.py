"""Regression tests for the defects found in the Stage A audit (docs/audit/MASTER_DEFECT_REGISTER.md). One test per finding."""
import pytest

from hooze.capabilities.knowledge import KnowledgeDoc, render_card, strip_internal, sync_documents
from hooze.capabilities.qualification import coerce_slot
from hooze.channels.base import PermanentSendError
from hooze.config_engine.compiler import compile_config
from hooze.config_engine.schema import BookingCfg, BusinessConfig, Offering, SalesProcess
from hooze.kernel.db import TenantDB
from hooze.packs.consult_and_book import _caps
from hooze.runtime import guards
from tests.conftest import CUSTOMER, make_world, realestate_config
from tests.fakes import Clock, FakeDB


@pytest.mark.parametrize("text", ["Heyyy", "Hiiii", "How far", "Good evening Mr. Ade", "Hello good evening sir", "Salam alaikum", "Compliments of the season"])
def test_hz011_common_greetings_are_recognised(text):
    assert guards.is_pure_greeting(text)


@pytest.mark.parametrize("text", ["hi, how much is the 2-bed?", "Hello I want a house in Lekki", "Good evening, is the duplex available?"])
def test_hz011_a_greeting_with_a_question_is_not_a_pure_greeting(text):
    assert not guards.is_pure_greeting(text)


async def test_hz010_a_reply_reduced_to_an_emoji_is_replaced(re_world):
    w = re_world
    w.llm.say("Sure, here are more photos of the apartment! 😊")            # claims photos, sends none -> sentence stripped
    await w.send("Can I see more photos?")
    reply = w.last_reply()
    assert guards.has_words(reply) and reply != "😊"


async def test_hz010_an_emoji_only_model_reply_is_never_sent(re_world):
    w = re_world
    w.llm.say("📸")
    await w.send("ok thanks for the info")
    assert guards.has_words(w.last_reply())


async def test_hz016_other_businesses_auto_replies_are_stored_but_not_answered(re_world):
    w = re_world
    out = await w.send("Thank you for contacting Acme Ltd. This is an automated response, we will get back to you shortly.")
    assert out.status == "ignored" and out.detail == "auto_reply" and w.replies() == [] and w.llm.calls == []
    assert w.db.rows("messages", direction="inbound")                       # still on record


def test_hz012_any_is_an_answer_so_the_question_is_not_asked_again():
    assert coerce_slot({"type": "enum", "values": ["living", "investment"]}, "Any") == (True, "any")
    assert coerce_slot({"type": "text"}, "doesn't matter") == (True, "any")
    assert coerce_slot({"type": "money"}, "either") == (True, "any")


async def test_hz027_no_request_request_in_the_booking_confirmation():
    bc = realestate_config(booking=BookingCfg(enabled=True, subject_label="property inspection request"))
    w = await make_world(bc)
    w.llm.say("", ("request_booking", {"subject": "Maitama Terrace", "preferred_time": "Saturday 10am"}))
    await w.send("Book an inspection of Maitama Terrace for Saturday 10am")
    assert "request request" not in w.last_reply() and "property inspection request" in w.last_reply()
    assert not any("request request" in t for t in w.replies("2348099999999"))


async def test_hz028_no_second_question_appended_when_the_reply_already_asks_one(food_world):
    w = food_world
    w.llm.say("Which size would you like? Regular or Large 🙂")
    await w.send("I want the potato box")
    assert w.last_reply().count("?") == 1


def test_hz025_tenantdb_rpc_cannot_be_redirected_to_another_tenant():
    class Rec:
        def __init__(self): self.calls = []
        def rpc(self, name, params): self.calls.append(params)
    r = Rec()
    TenantDB(r, "tenant-A").rpc("match_knowledge", {"p_tenant_id": "tenant-B", "p_count": 5})
    assert r.calls[0]["p_tenant_id"] == "tenant-A"


def test_hz002_offerings_with_the_same_long_name_get_distinct_stable_ids():
    base = "Luxury 5 bedroom fully detached duplex with BQ and swimming pool"
    bc = BusinessConfig.model_validate({"identity": {"name": "A"}, "sales_process": {"goal": "consult_and_book"},
                                        "offerings": [{"name": base + " in Lekki Phase 1"}, {"name": base + " in Ikoyi"}, {"name": "3-Bed Flat, Lekki"}, {"name": "3 Bed Flat Lekki"}]})
    ids = [d.external_id for d in compile_config(bc).knowledge_docs]
    old_first_id = "offering:" + "luxury-5-bedroom-fully-detached-duplex-with-bq-and-swimming-pool-in-lekki-phase-1"[:60]   # the id it had before the fix
    assert len(set(ids)) == 4 and ids[0] == old_first_id and ids[1] == old_first_id + "-2"      # the first keeps its id: nothing re-embedded


async def test_hz001_activation_past_the_1000_row_api_cap_embeds_nothing_twice():
    db = FakeDB(Clock(), max_rows=1000)                                    # behaves like Supabase's default max-rows
    tdb = TenantDB(db, "t1")
    calls = {"n": 0}
    async def emb(_t):
        calls["n"] += 1
        return [0.1] * 8
    docs = [KnowledgeDoc(external_id=f"offering:p{i}", title=f"Listing {i}", content=f"House {i}", kind="offering") for i in range(1500)]
    await sync_documents(tdb, emb, docs, source="config")
    first = calls["n"]
    stats = await sync_documents(tdb, emb, docs, source="config")
    assert first == 1500 and calls["n"] == first and stats["unchanged"] == 1500 and stats["deactivated"] == 0


def test_hz003_internal_details_never_reach_cards_or_record_text():
    bc = realestate_config(offerings=[Offering(name="Maitama Terrace", description="4 bed", price_minor=1,
                                               details={"location": "Maitama", "Internal notes": "owner wants quick sale", "commission": "5%", "Landlord phone": "0803"})])
    card_fields = [f["field"] for f in _caps(bc)["knowledge"]["card_fields"]]
    assert "location" in card_fields and not {"Internal notes", "commission", "Landlord phone"} & set(card_fields)
    doc = compile_config(bc).knowledge_docs[0]
    assert "owner wants" not in doc.content and "5%" not in doc.content and "Internal notes" not in doc.data
    # records compiled BEFORE this fix: the card and the prompt text are filtered at render time
    old = {"title": "Old", "content": "Nice house. Internal notes: owner wants quick sale Commission: 5% Price: ₦1", "data": {"commission": "5%", "location": "Jabi"}}
    assert "5%" not in render_card(old, [{"field": "title"}, {"field": "commission"}, {"field": "location"}])
    assert "owner wants" not in strip_internal(old["content"]) and "Price: ₦1" in strip_internal(old["content"])


async def test_hz008_a_refused_send_is_not_retried_with_another_ai_call(re_world):
    w = re_world
    async def refuse(*a, **k):
        raise PermanentSendError("Evolution /message/sendText 400: number not on WhatsApp")
    w.adapter.send_text = refuse
    w.pipeline.raise_errors = False
    w.llm.say("Hello! How can I help?")
    out = await w.send("I'm looking for a flat")
    assert out.status == "send_failed" and "SEND_REFUSED" in w.sink.names()


async def test_no_question_twice_after_any(re_world):
    """'any' to the purpose question is recorded; the assistant is no longer told it still needs it."""
    w = re_world
    w.llm.say("Noted.", ("record_slots", {"slots": {"purpose": "any"}}))
    await w.send("any")
    w.llm.say("ok")
    await w.send("What do you have?")
    assert "- purpose: any" in w.llm.calls[-1]["system"] and "- purpose: Purpose" not in w.llm.calls[-1]["system"]


# ── HZ-005: a slow primary no longer costs the customer its whole timeout ──
class _Timed:
    def __init__(self, name, delay=0.0, fail=False):
        self.name, self.delay, self.fail, self.calls, self.cancelled = name, delay, fail, 0, False
    async def generate(self, **kw):
        import asyncio
        self.calls += 1
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.fail:
            raise RuntimeError(f"{self.name} 503 high demand")
        return f"answer from {self.name}"


async def test_hz005_a_slow_primary_is_hedged_and_the_first_good_answer_wins():
    import time
    from hooze.llm.gateway import LLMGateway
    slow, fast = _Timed("gemini", delay=3.0), _Timed("groq", delay=0.05)
    gw = LLMGateway([slow, fast], timeout=8, provider_cooldown=0, hedge_after=0.1)
    t0 = time.monotonic()
    text, who = await gw.generate("t", system="s", prompt="p")
    assert who == "groq" and text == "answer from groq" and time.monotonic() - t0 < 1.0     # not 3 s, not the 8 s timeout
    import asyncio
    await asyncio.sleep(0.01)                                                                 # cancellation lands on the next loop tick
    assert slow.cancelled                                                                     # the losing call is abandoned


async def test_a_slow_primary_that_still_answers_first_is_not_reported_as_a_fallback():
    # the live-model run (Dec 2026): Groq often takes 3-5 s, past the 2.5 s hedge, and still wins. That raised "LLM_FALLBACK_USED" every
    # time, which feeds the "primary AI provider keeps failing" alert. Only a backup that actually answers (or a failure) counts.
    from hooze.kernel.events import EventBus, MemorySink
    from hooze.llm.gateway import LLMGateway
    sink = MemorySink()
    gw = LLMGateway([_Timed("groq", delay=0.3), _Timed("gemini", delay=2.0)], timeout=8, provider_cooldown=0, hedge_after=0.1, events=EventBus([sink]))
    _, who = await gw.generate("t", system="s", prompt="p")
    assert who == "groq" and "LLM_FALLBACK_USED" not in sink.names()
    gw = LLMGateway([_Timed("groq", delay=2.0), _Timed("gemini", delay=0.05)], timeout=8, provider_cooldown=0, hedge_after=0.1, events=EventBus([sink]))
    _, who = await gw.generate("t", system="s", prompt="p")
    assert who == "gemini" and sink.names().count("LLM_FALLBACK_USED") == 1
    import asyncio
    await asyncio.sleep(0.01)                                                                 # let the losing call's cancellation land


async def test_hz005_a_fast_primary_is_used_alone():
    from hooze.llm.gateway import LLMGateway
    a, b = _Timed("groq", delay=0.01), _Timed("gemini")
    _, who = await LLMGateway([a, b], timeout=8, provider_cooldown=0, hedge_after=0.5).generate("t", system="s", prompt="p")
    assert who == "groq" and b.calls == 0


async def test_hz005_a_primary_that_fails_fast_falls_through_immediately_and_both_failing_still_raises():
    import pytest as _pt
    from hooze.llm.gateway import LLMGateway, LLMUnavailable
    a, b = _Timed("groq", fail=True), _Timed("gemini", delay=0.01)
    _, who = await LLMGateway([a, b], timeout=8, provider_cooldown=0, hedge_after=0.5).generate("t", system="s", prompt="p")
    assert who == "gemini"
    with _pt.raises(LLMUnavailable):
        await LLMGateway([_Timed("x", fail=True), _Timed("y", delay=0.2, fail=True)], timeout=8, provider_cooldown=0, hedge_after=0.05).generate("t", system="s", prompt="p")
