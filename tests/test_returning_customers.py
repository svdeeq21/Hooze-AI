"""Returning customers (audit HZ-013): a sale that ended (booked, lost, won) or a chat the team took over must never lock a customer out.

* The chat: BOOKED and LOST are no longer dead ends. A booked customer can ask about another option, book another visit or move theirs;
  someone who said no can come back. "ok thanks" after a no reopens nothing.
* The lead: a lost lead is reopened; a won deal stays won and the new enquiry is a new lead. A person's decision made a moment ago stands.
* The hand-off: when the team took a chat over and then went quiet, the customer is answered again after the agency's hand-back time.
* Product logic reaches every client at once: the running playbook is the code's, not the copy frozen at activation.
"""
import re

import pytest

from hooze.packs.catalog_order import PLAYBOOK as ORDER_PLAYBOOK
from hooze.packs.consult_and_book import PACK, PLAYBOOK
from hooze.runtime.guards import is_acknowledgement
from hooze.runtime.models import Action, Interpretation
from hooze.runtime.pipeline import with_current_playbook
from hooze.runtime.playbook import PlaybookSpec, TurnFacts
from tests.conftest import CUSTOMER, STAFF, make_world
from tests.portal_world import EMAILS, PASSWORDS, lagos_config, seed_portal
from tests.test_api import client, container


def facts(text="", intent=None, tools=()):
    return TurnFacts(intent=intent, text=text, tools_ok=set(tools))


# ── the conversation playbook ──────────────────────────────────────────
def test_acknowledgements_are_told_apart_from_real_messages():
    for t in ["ok", "Ok thank you sir", "noted 👍", "Thanks so much!", "bye", "👍", "", "alright, thanks a lot", "ok ma"]:
        assert is_acknowledgement(t), t
    for t in ["ok, do you have a 2 bed?", "is it still available", "hi", "Hello, I'm back", "I want to see the Ajah one", "thanks, how much is it?"]:
        assert not is_acknowledgement(t), t


def test_lost_and_booked_customers_can_come_back_but_a_polite_goodbye_reopens_nothing():
    nxt = PLAYBOOK.next_state
    # someone who said no
    assert nxt("LOST", facts("Do you have something cheaper in Yaba?", "question")) == "DISCOVERY"
    assert nxt("LOST", facts("Hello, I'm back", "greeting")) == "DISCOVERY"
    assert nxt("LOST", facts("ok thanks", "question")) == "LOST"              # the label says "question"; the words say goodbye
    assert nxt("LOST", facts("👍", "other")) == "LOST"
    assert nxt("LOST", facts("not now", "not_interested")) == "LOST"
    assert nxt("LOST", facts("show me", "question", ["share_listing"])) == "PRESENTING"
    assert nxt("LOST", facts("Saturday 10am please", "booking", ["request_booking"])) == "BOOKED"
    assert nxt("LOST", facts("I'd like to view it", "booking")) == "BOOKING"
    # someone whose visit is already requested
    assert nxt("BOOKED", facts("What's the address?", "question")) == "BOOKED"   # a question about the booking keeps the booking
    assert nxt("BOOKED", facts("show me the duplex", "question", ["share_item"])) == "PRESENTING"
    assert nxt("BOOKED", facts("Can I also see the Ikoyi one on Monday?", "booking")) == "BOOKING"
    assert nxt("BOOKED", facts("actually I want 4 bedrooms now", "question", ["update_requirements"])) == "DISCOVERY"
    assert nxt("BOOKED", facts("Monday 2pm", "booking", ["request_booking"])) == "BOOKED"
    # "*" still never means a terminal state
    assert nxt("BOOKED", facts("no longer interested", "not_interested")) == "BOOKED"
    assert PLAYBOOK.validate_spec() == [] and ORDER_PLAYBOOK.validate_spec() == []


def test_showing_a_live_listing_moves_the_chat_forward_like_any_option():
    """Before: only share_item (offerings in the setup) counted, so with live listings on the chat never reached PRESENTING."""
    assert PLAYBOOK.next_state("DISCOVERY", facts("show me", "question", ["share_listing"])) == "PRESENTING"
    assert PLAYBOOK.next_state("REFINING", facts("that one", "question", ["share_listing"])) == "PRESENTING"


def test_the_running_playbook_is_the_codes_not_the_copy_frozen_at_activation():
    stale = PlaybookSpec(initial="NEW", states=[s.model_copy() for s in PLAYBOOK.states], transitions=[])   # an old copy: no way out of anything
    from hooze.runtime.config import Persona, RuntimeConfig
    cfg = RuntimeConfig(persona=Persona(business_name="Test"), playbook=stale, intents=["question"])
    live = with_current_playbook(cfg, {"sales_process": {"goal": "consult_and_book"}})
    assert live.playbook == PACK.playbook and live.intents == PACK.intents
    assert with_current_playbook(cfg, {"sales_process": {"goal": "something-unknown"}}).playbook == stale
    assert with_current_playbook(cfg, None).playbook == stale


# ── through the pipeline ───────────────────────────────────────────────
@pytest.fixture
async def lagos():
    w = await make_world(lagos_config(), tenant_name="lagos-homes")
    w.seed = await seed_portal(w)
    send = w.send
    async def paced(text, *a, **k):
        w.clock.advance(seconds=40)
        return await send(text, *a, **k)
    w.send = paced
    return w


def conv(w):
    contact = w.db.rows("contacts", phone=CUSTOMER)[0]
    return w.db.rows("conversations", contact_id=contact["id"])[0]


def share(title):
    def go(sys_text, prompt):
        ref = re.search(r"\[(L\d+)\] " + re.escape(title), sys_text).group(1)
        return Interpretation(reply="Here it is!", intent="question", actions=[Action(function="share_listing", args={"ref": ref})])
    return go


async def test_a_customer_who_said_no_comes_back_weeks_later_and_is_helped(lagos):
    w = lagos
    w.llm.say("Great, which area?", intent="question")
    await w.send("I want to rent a flat")
    w.llm.say("No problem at all. If anything changes, just message me.", intent="not_interested")
    await w.send("I'm not interested anymore, thanks")
    assert conv(w)["state"] == "LOST"
    w.llm.say("You're welcome!", intent="question")
    await w.send("ok thanks")
    assert conv(w)["state"] == "LOST"
    w.clock.advance(days=21)
    w.llm.say("Welcome back! Yes — I have a few. What's your budget?", intent="question")
    await w.send("Hello again, do you still have 3 bedroom flats in Lekki?")
    assert conv(w)["state"] == "DISCOVERY" and w.last_reply().startswith("Welcome back")
    assert any(e["event"] == "CONVERSATION_REOPENED" and e["metadata"]["from_state"] == "LOST" for e in w.sink.events)
    lost_goal = next(s.goal for s in PLAYBOOK.states if s.name == "LOST")
    assert "help them fully" in lost_goal                     # the reply to the returning message is written with this goal in the prompt


async def test_a_chat_left_in_another_business_s_state_is_restarted_once(lagos):
    w = lagos
    w.llm.say("Welcome! Rent or buy?", intent="question")
    await w.send("Do you have flats?")
    c = conv(w)
    await w.tdb.table("conversations").update({"state": "CHECKOUT", "summary": "Ordered jollof rice and paid."}).eq("id", c["id"]).execute()
    w.llm.say("Great — which area?", intent="question")
    await w.send("I want to rent a flat")
    c = conv(w)
    assert c["state"] != "CHECKOUT" and c["summary"] == ""
    w.llm.say("Noted.", intent="question")
    await w.send("Lekki")
    assert [e for e in w.sink.events if e["event"] == "STATE_NORMALISED"].__len__() == 1


# ── leads ──────────────────────────────────────────────────────────────
async def login(c, role="admin"):
    r = await c.post("/v1/portal/auth/login", json={"email": EMAILS[role], "password": PASSWORDS[role]})
    return {"authorization": f"Bearer {r.json()['token']}"}


async def test_a_lost_lead_reopens_when_the_customer_comes_back_and_the_team_is_told(lagos):
    w = lagos
    w.llm.say("I have a few options in Lekki.", intent="question")
    await w.send("I want to rent a 3 bed in Lekki, budget 5m")
    lead = w.db.rows("leads")[0]
    async with client(container(w)) as c:
        h = await login(c)
        assert (await c.patch(f"/v1/portal/leads/{lead['id']}", json={"stage": "lost", "lost_reason": "Budget too low"}, headers=h)).status_code == 200
    # the same evening: a polite goodbye, then a person's decision a moment ago is left alone
    w.llm.say("You're welcome!", intent="question")
    await w.send("ok thank you")
    w.llm.script.append(share("3-Bed Flat, Admiralty Road"))
    await w.send("Actually show me the Admiralty Road one")
    assert w.db.rows("leads", id=lead["id"])[0]["stage"] == "lost"
    # three days later they are back for real
    w.clock.advance(days=3)
    w.llm.say("Here are the closest options.", intent="question")
    await w.send("I've raised my budget, what do you have in Lekki now?")
    w.llm.script.append(share("3-Bed Flat, Admiralty Road"))
    await w.send("Send me the Admiralty Road one")
    now = w.db.rows("leads", id=lead["id"])[0]
    assert now["stage"] == "engaged" and now["lost_reason"] is None and now["priority"] == "high"
    ev = [e for e in w.db.rows("lead_events", lead_id=lead["id"]) if e["kind"] == "reopened"]
    assert len(ev) == 1 and ev[0]["data"] == {"from": "lost", "lost_reason": "Budget too low"}
    assert any(n["kind"] == "lead_returned" and n["title"].endswith("is back") for n in w.db.rows("notifications"))
    assert len(w.db.rows("leads")) == 1


async def test_a_won_deal_stays_won_and_the_new_enquiry_is_a_new_lead_for_the_same_agent(lagos):
    w = lagos
    agent = w.seed["users"]["agent"]["id"]
    w.llm.say("Two options in Lekki.", intent="question")
    await w.send("I want to rent a 3 bed in Lekki, budget 5m")
    old = w.db.rows("leads")[0]
    async with client(container(w)) as c:
        h = await login(c)
        assert (await c.patch(f"/v1/portal/leads/{old['id']}", json={"stage": "won", "assigned_user_id": agent}, headers=h)).status_code == 200
        w.clock.advance(days=200)
        w.llm.say("Welcome back! I have one in Sangotedo.", intent="question")
        await w.send("Hello, I now want to rent a 4 bedroom duplex in Ajah")
        w.llm.script.append(share("4-Bed Semi-Detached Duplex, Sangotedo"))
        await w.send("Show me that one")
        leads = sorted(w.db.rows("leads"), key=lambda l: l["created_at"])
        assert [l["stage"] for l in leads] == ["won", "matched"] and leads[1]["assigned_user_id"] == agent
        created = next(e for e in w.db.rows("lead_events", lead_id=leads[1]["id"]) if e["kind"] == "created")
        assert created["data"] == {"returning": True, "previous_lead_id": old["id"]}
        assert any(n["kind"] == "lead_returned" and "new enquiry" in n["title"] for n in w.db.rows("notifications"))
        # the portal's conversation page links the OPEN lead; reopening the old one while the new one is open is refused plainly
        cid = conv(w)["id"]
        h = await login(c)                                                     # 200 days later: a fresh session
        assert (await c.get(f"/v1/portal/conversations/{cid}/messages", headers=h)).json()["lead"]["id"] == leads[1]["id"]
        r = await c.patch(f"/v1/portal/leads/{old['id']}", json={"stage": "negotiation"}, headers=h)
        assert r.status_code == 409 and "already has an open lead" in r.json()["detail"]


# ── hand-off: the team took over, then went quiet ───────────────────────
async def test_the_assistant_answers_again_after_the_team_has_been_silent_for_the_hand_back_time(lagos):
    w = lagos
    w.llm.say("Sure.", intent="question")
    await w.send("I want to rent in Lekki")
    await w.send("I want to speak to a human please")
    assert conv(w)["status"] == "handoff"
    w.clock.advance(hours=2)
    out = await w.send("Hello? Anyone there?")
    assert out.status == "paused"
    assert any(n["kind"] == "customer_waiting" for n in w.db.rows("notifications"))
    await w.send("Still waiting")                                               # at most one "waiting" notice an hour
    assert len([n for n in w.db.rows("notifications") if n["kind"] == "customer_waiting"]) == 1
    w.clock.advance(hours=23)
    w.llm.say("Hi again! How can I help?", intent="greeting")
    out = await w.send("Hi, I'm back. Do you have anything in Ajah?")
    assert out.status == "replied" and w.last_reply() == "Hi again! How can I help?"
    c = conv(w)
    contact = w.db.rows("contacts", phone=CUSTOMER)[0]
    assert c["status"] == "active" and contact["ai_paused"] is False
    notes = [m["content"] for m in w.db.rows("messages", conversation_id=c["id"]) if m["sender_type"] == "system"]
    assert notes[-1] == "The assistant took the chat back: no reply from the team for 24 hours."
    assert any("wrote again after 24 hours" in t and f"PAUSE {CUSTOMER}" in t for t in w.adapter.texts(STAFF))
    assert any(n["kind"] == "handoff_resumed" for n in w.db.rows("notifications"))
    assert any(e["event"] == "HANDOFF_AUTO_RESUMED" for e in w.sink.events)


async def test_a_team_member_who_is_still_talking_keeps_the_chat_and_zero_means_never(lagos):
    w = lagos
    w.llm.say("Sure.", intent="question")
    await w.send("I want to rent in Lekki")
    cid = conv(w)["id"]
    async with client(container(w)) as c:
        w.clock.advance(hours=20)
        h = await login(c, "agent")
        assert (await c.post(f"/v1/portal/conversations/{cid}/send", json={"text": "Hi, Tola here. I'll call you shortly."}, headers=h)).status_code == 200
        w.clock.advance(hours=10)                                               # 30 h since the assistant, 10 h since Tola
        h = await login(c, "agent")
        assert (await c.post(f"/v1/portal/conversations/{cid}/assistant/pause", headers=h)).status_code == 200
        assert (await w.send("Ok, waiting for your call")).status == "paused"
        # the agency turns the automatic hand-back off
        owner = await login(c, "owner")
        s = (await c.get("/v1/portal/settings", headers=owner)).json()
        assert s["handback_hours"] == 24
        body = {k: v for k, v in s["settings"].items() if k in ("inspection_hours", "slot_minutes", "holidays", "closure", "escalation", "auto_assign")}
        assert (await c.put("/v1/portal/settings", json={**body, "handback_hours": 0}, headers=owner)).status_code == 200
        assert (await c.get("/v1/portal/settings", headers=owner)).json()["handback_hours"] == 0
        w.clock.advance(days=10)
        assert (await w.send("Hello??")).status == "paused"
        notes = [m["content"] for m in w.db.rows("messages", conversation_id=cid) if m["sender_type"] == "system"]
        assert "Agent Person took over this chat." in notes
