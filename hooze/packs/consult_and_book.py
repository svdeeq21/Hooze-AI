"""Pack: consult -> present verified options -> book a visit/appointment/call.

Distilled from pd `conversation_state.py` + `state_prompts.py` (PD_STATE_GOALS) + `follow_up_engine`
IDLE_THRESHOLD_HOURS. State names are generic (COLD->NEW, PITCH->PRESENTING, SOFT_CLOSE->CONFIRMING,
CALL_INVITE->BOOKING, DEAD->LOST); the PD rules survive as edges:
  * "show me"/a shared record from any early state -> PRESENTING; there is NO edge back to DISCOVERY
    from PRESENTING or later (pd's "DISCOVERY never after PITCH" as graph structure).
  * a booking intent from any active state jumps to BOOKING (pd's viewing-request hard interrupt).
  * BOOKED and LOST end a sale, not the customer (audit HZ-013): someone whose visit is booked can ask about another option, book
    another visit or move theirs; someone who said no can come back. "ok, thanks, bye" after a no never reopens anything.
  * share_item (offerings in the configuration) and share_listing (live listings) are the same step: showing an option.
Real estate, dental, schools, car dealers, salons and clinics are all this pack with different data.
"""
from hooze.packs import Pack
from hooze.runtime.playbook import Condition as C, PlaybookSpec, StateSpec as S, Transition as T

ACTIVE = ["NEW", "DISCOVERY", "PRESENTING", "REFINING", "CONFIRMING", "BOOKING", "NURTURE"]
SHARE = ["share_item", "share_listing"]

PLAYBOOK = PlaybookSpec(
    initial="NEW",
    states=[
        S(name="NEW", goal="Welcome them briefly and find out what they're looking for. One question only."),
        S(name="DISCOVERY", goal="Understand their needs through natural conversation, one question at a time. Infer instead of interrogating; record what they state with record_slots.",
          idle_after_hours=24, nudges=["Hi {name}, just checking in — are you still looking? Tell me what matters most and I'll narrow it down.", "Hi {name}, happy to keep helping whenever you're ready.", "Hi {name}, last check-in from me — message anytime if you'd like to continue."]),
        S(name="PRESENTING", goal="Present verified records that fit what they told you (propose sharing them). Do not re-ask qualifying questions. Flag anything that doesn't match their stated requirements.",
          idle_after_hours=48, nudges=["Hi {name}, did you get a chance to look at what I sent? Happy to answer any questions.", "Hi {name}, want me to show you a couple of other options?", "Hi {name}, shall I keep an eye out for something closer to what you want?"]),
        S(name="REFINING", goal="They want something different. Ask what to change (one question), then present better-fitting records.", idle_after_hours=48,
          nudges=["Hi {name}, I've got a few more options that might fit better — want to see them?", "Hi {name}, still looking? Tell me what to adjust and I'll refine it.", "Hi {name}, I'm here whenever you want to continue."]),
        S(name="CONFIRMING", goal="Check alignment after presenting: does this fit? If yes, move to booking; if not, learn what to change. Do not present more before hearing back.", idle_after_hours=24,
          nudges=["Hi {name}, does that one feel right for you? I can arrange a time if you'd like.", "Hi {name}, want me to set up a time to see it?", "Hi {name}, just following up — let me know how you'd like to proceed."]),
        S(name="BOOKING", goal="They're ready. Ask which day/time suits them; once you have a specific record and a preferred time, propose request_booking.", idle_after_hours=12, escalate_after_nudges=1,
          nudges=["Hi {name}, what day works best for you? I'll lock in the request with the team."]),
        S(name="NURTURE", goal="Not ready yet. Stay light, no pressure; answer questions and keep the door open.", idle_after_hours=120,
          nudges=["Hi {name}, a quick note from us — if your plans have moved forward, I'm glad to pick up where we left off."]),
        S(name="BOOKED", terminal=True, goal="Their request is with the team, who will confirm the time. Answer questions about it. If they want something else, "
                                              "another option or another visit, help them exactly as you would a new enquiry."),
        S(name="LOST", terminal=True, goal="They said they're not interested: never chase them. If they write again with a question or new interest, "
                                            "welcome them back and help them fully, as a new enquiry."),
    ],
    transitions=[
        T(**{"from": ["*", "LOST", "BOOKED"], "to": "BOOKED", "when": C(tool_ok=["request_booking"])}),
        T(**{"from": ["*"], "to": "LOST", "when": C(intent_in=["not_interested"])}),
        T(**{"from": ACTIVE, "to": "BOOKING", "when": C(intent_in=["booking"])}),
        # a customer who comes back (HZ-013): only on something real, never on "ok thanks"
        T(**{"from": ["LOST", "BOOKED"], "to": "PRESENTING", "when": C(tool_ok=SHARE)}),
        T(**{"from": ["LOST", "BOOKED"], "to": "BOOKING", "when": C(intent_in=["booking"], substantive=True)}),
        T(**{"from": ["LOST", "BOOKED"], "to": "DISCOVERY", "when": C(tool_ok=["update_requirements"])}),
        T(**{"from": ["LOST"], "to": "DISCOVERY", "when": C(intent_in=["greeting", "question", "objection", "other"], substantive=True)}),
        T(**{"from": ["NEW", "DISCOVERY", "REFINING", "NURTURE"], "to": "PRESENTING", "when": C(tool_ok=SHARE)}),
        T(**{"from": ["NEW", "DISCOVERY", "BOOKING"], "to": "NURTURE", "when": C(keywords_any=[r"\bjust (browsing|looking)\b", r"\bnot ready\b", r"\bmaybe later\b", r"\bnot now\b"])}),
        T(**{"from": ["NEW"], "to": "DISCOVERY", "when": C(always=True)}),
        T(**{"from": ["DISCOVERY"], "to": "PRESENTING", "when": C(slots_complete=True)}),
        T(**{"from": ["PRESENTING"], "to": "CONFIRMING", "when": C(always=True)}),
        T(**{"from": ["CONFIRMING"], "to": "REFINING", "when": C(keywords_any=[r"\bnot really\b", r"\bnot quite\b", r"\bsomething else\b", r"\bother options\b", r"\bnot this\b", r"\bnot for me\b"])}),
        T(**{"from": ["REFINING"], "to": "PRESENTING", "when": C(tool_ok=SHARE)}),
        T(**{"from": ["NURTURE"], "to": "DISCOVERY", "when": C(intent_in=["question", "order"])}),
    ],
)


def _caps(bc) -> dict:
    slots = [s.model_dump() for s in bc.qualification_slots]
    seen: list[str] = []
    from hooze.capabilities.knowledge import is_internal_key
    for o in bc.offerings:
        for k in o.details:
            if k not in seen and not is_internal_key(k):
                seen.append(k)
    fmt = {"location": "📍 {v}", "price": "💰 {v}"}
    card = [{"field": "title", "fmt": "*{v}*"}] + [{"field": k, "fmt": fmt.get(k, f"{k.replace('_', ' ').title()}: {{v}}")} for k in seen]
    if any(o.url for o in bc.offerings):
        card.append({"field": "url", "fmt": "🔗 {v}"})      # the listing's own page/brochure link: it was stored but never shown on the card
    caps: dict = {}
    knowledge = {"top_k": 5, "threshold": 0.30, "card_fields": card, "share_media": True}
    if bc.inventory.source == "listings":
        # FIRST, so its reading of the latest message (budget, area, "the second one") is in the slots before qualification asks anything
        caps["listings"] = {**bc.inventory.model_dump(exclude={"source", "match_offerings"}), "max_media": 4}
    else:
        from hooze.config_engine.offerings_inventory import offerings_listings_caps
        from_offerings = offerings_listings_caps(bc)
        if from_offerings:
            # properties typed into the configuration get the same structured search as live listings (demo review, Dec 2026); the
            # knowledge search keeps the FAQs and policies, without the properties a second time under other refs
            caps["listings"] = from_offerings
            knowledge["skip_kinds"] = ["offering"]
    caps |= {"qualification": {"slots": slots, "stuck_after_user_messages": bc.stuck_after_user_messages},
            "knowledge": knowledge,
            "nudges": {"enabled": True, "dry_run": True, "window": [8, 20], "max_steps": 3}}   # dry-run until reviewed on real conversations
    if bc.booking.enabled:
        caps["booking"] = {"subject_label": bc.booking.subject_label}
    caps["leads"] = {}                       # every enquiry becomes a lead in the agency portal (needs migration 0011; harmless without it)
    return caps


PACK = Pack(goal="consult_and_book", playbook=PLAYBOOK, capabilities=_caps,
            intents=["greeting", "question", "booking", "objection", "human_request", "not_interested", "other"],
            rules=["Ground every recommendation in the records in CONTEXT (PROPERTY SEARCH or RELEVANT RECORDS). If nothing meets the customer's requirement, say so plainly and walk them through the closest real options; never offer to search further.",
                   "Do not push a booking before the customer has seen a record and shown clear interest; once they do, move straight to booking."])
