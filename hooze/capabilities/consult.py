"""How the assistant LEADS a property enquiry: who it is for, why they need it, and when to stop asking and show what we have.

From the demo review (Dec 2026). Testers who asked for "a 4-bed in Ikoyi with a pool" were either asked the same questions again and again
or pulled around by the customer ("what else?", "anything cheaper?") while the assistant never took a position. A good agent does this:

  * A SPECIFIC ask ("I'm looking for a 3-bed in Lekki under ₦8m") gets one question first: "Is this for you, or are you asking for a
    client?" They may hear in passing whether we have something like it, but not the list yet.
  * FOR A CLIENT (an agent, a broker, someone buying for a boss or a relative): straight to business. The matching options with the facts a
    client needs, at most one question about the client's must-haves.
  * FOR THEMSELVES: calm and consultative. Learn why they need it (who will live there, what the move is for, where they work, when),
    one question at a time and no more than two, check that what they asked for fits that need, then recommend with reasons.
  * Never more than a couple of questions before they see something. "Just show me", "what do you have?", "I already told you" means:
    show now, ask nothing first.

Everything here is pure and deterministic: it reads the customer's words and what the assistant already did, and returns instructions for
the prompt. The model still writes every word the customer reads. Nothing here knows about real estate except the example sentences.
"""
from __future__ import annotations
import re
from typing import Optional

CLIENT = re.compile(r"\b(my|a|our|the) (client|clients|customer|principal|boss|oga|madam|employer|company|organi[sz]ation|expatriate|expat)\b|"
                    r"\bfor (a|my|our) (client|customer|boss|oga|principal|friend|relative|brother|sister|uncle|aunt|aunty|cousin|in-law)\b|"
                    r"\bon behalf of\b|\bi'?m an? (agent|realtor|broker|estate agent|property agent|consultant)\b|\b(i am|we are) (agents|realtors|brokers)\b|"
                    r"\bfor someone( else)?\b|\bnot for me\b|\bmy (clients?|buyers?|tenants?)\b", re.I)
SELF = re.compile(r"\b(for (me|myself|my family|us|my wife|my husband|my kids|my children|my household|our family)|(it'?s|its) for me|personal use|own use|"
                  r"i (want|need|plan|intend) to (live|move|relocate|stay)|(i'?m|i am|we'?re|we are) (relocating|moving)|to live in|"
                  r"(i|we) (will|would|'ll) be (living|staying)|for my (own|personal)|myself)\b", re.I)
# why they need it: the sentence that says so is kept as their own words
PURPOSE_CUES = re.compile(r"\b(live|living|relocat\w*|moving|move in|family|wife|husband|kids|children|household|school|work(ing|s)?\b|office|commute|close to|"
                          r"near my|invest\w*|rental income|rent it out|resell|flip|business|shop|retire\w*|getting married|wedding|newly married|parents|"
                          r"expand\w*|bigger space|more space|downsiz\w*|upgrade|holiday|vacation|airbnb|short-?let it)\b", re.I)
PUSHBACK = re.compile(r"\b(just (show|send|tell|give)( me)?|show me (what|the|your|some|all)|what (do|have) you (have|got)|what('?s| is) available|"
                      r"any(thing)? available|list (them|it|what|all)|stop asking|too many questions|(so )?many questions|(you'?re|you are|you keep) asking|"
                      r"i (already|just) (told|said|gave)|i said\b|i told you|answer (me|my question)|why (are|do) you (keep )?ask\w*|enough( with the)? questions|"
                      r"get to the point|send (me )?(the )?(options|properties|listings|list)|what are (the|my) options|options\?|wetin you get|wetin dey)\b", re.I)
OVERVIEW = re.compile(r"\b(what (do|have) you (have|got)|what('?s| is) available|what (properties|houses|options) (do you have|are there|are available)|"
                      r"show me (all|everything|what you have|your (properties|listings|houses))|(all|your) (properties|listings)|full list|"
                      r"anything available|wetin you get|wetin dey)\b", re.I)
ASKED_WHO = re.compile(r"\b(for you(rself)?|yourself|your own (use|family)|you personally)\b.{0,80}\b(client|someone else|on behalf|a customer|somebody)\b|"
                       r"\b(client|on behalf of|someone else)\b.{0,80}\b(for you(rself)?|yourself)\b", re.I | re.S)

MAX_PURPOSE_QUESTIONS = 2       # "why do you need it?" questions for someone buying for themselves, before recommending
MAX_QUESTIONS_BEFORE_SHOWING = {"self": 3, None: 2}   # in a row, with nothing shown yet (the who-question counts); a client's broker sees options at once


def who_for_in(text: str) -> Optional[str]:
    """"client" / "self" from the customer's own words, or None. A client cue wins ("for my client, not for me")."""
    t = text or ""
    if CLIENT.search(t):
        return "client"
    if SELF.search(t):
        return "self"
    return None


def purpose_in(text: str) -> Optional[str]:
    """The sentence in which they say why they need it, in their words (at most 160 characters), or None."""
    for sentence in re.split(r"(?<=[.!?\n])\s+", (text or "").strip()):
        if PURPOSE_CUES.search(sentence) and len(sentence.split()) >= 3:
            return " ".join(sentence.split())[:160]
    return None


def pushback_in(text: str) -> bool:
    return bool(PUSHBACK.search(text or ""))


def wants_overview(text: str) -> bool:
    return bool(OVERVIEW.search(text or ""))


def asked_who_in(reply: str) -> bool:
    return bool(ASKED_WHO.search(reply or ""))


def specific(req: dict) -> bool:
    """A concrete ask: the kind or size of thing plus where, how much or what kind of deal ("a 3-bed in Lekki", "land for ₦50m")."""
    what = bool(req.get("item_types") or req.get("attrs"))
    frame = bool(req.get("locations") or req.get("max_price_minor") or req.get("category"))
    n = sum(1 for k in ("category", "item_types", "locations", "max_price_minor", "attrs", "features") if req.get(k))
    return (what and frame) or n >= 3


def mode(mem: dict, req: dict, *, text: str, criteria: bool) -> str:
    """What this turn should do: ask_who | consult | broker | recommend | present_now | discover."""
    who, shown_any, asks = mem.get("who"), bool(mem.get("shown_any") or mem.get("shown")), int(mem.get("asks") or 0)
    if pushback_in(text) or wants_overview(text):
        return "present_now"
    if who is None and not mem.get("asked_who") and not shown_any and specific(req):
        return "ask_who"
    if who == "client":
        return "broker"                                     # broker mode presents straight away anyway
    if asks >= MAX_QUESTIONS_BEFORE_SHOWING.get(who, 2) and not shown_any and criteria:
        return "present_now"
    if who == "self" and not mem.get("purpose") and int(mem.get("purpose_asks") or 0) < MAX_PURPOSE_QUESTIONS and not shown_any:
        return "consult"
    if who == "self":
        return "recommend"
    return "discover" if not criteria else "recommend"


def directive(m: str, mem: dict, *, has_options: bool, nothing_fits: bool) -> list[str]:
    """The HOW TO LEAD lines for the prompt."""
    purpose = mem.get("purpose")
    out = ["HOW TO LEAD THIS TURN (you are the expert guiding them; never let the chat drift. Where this differs from the stage goal, this wins):"]
    if m == "ask_who":
        out.append("• WHO IS IT FOR — not known. In this message: acknowledge what they asked in a few words; you may say in ONE line whether we have "
                   "something like it (\"we do have a couple of 3-beds in Lekki around that price\")" + (" or that we don't have exactly that" if nothing_fits else "")
                   + ", but don't list or describe options yet. Then ask, warmly: \"Is this for you, or are you looking on behalf of a client?\" "
                   "Ask nothing else, and never ask it twice.")
    elif m == "broker":
        out.append("• FOR A CLIENT — they're sourcing for someone else. Be efficient, broker to broker: present the options that fit now, with the facts a "
                   "client decides on (price and fees, title/documents, size, exact area). No lifestyle questions. At most ONE question, only if the "
                   "client's must-haves would change which options fit. Offer the full details/photos (share_listing) and an inspection.")
    elif m == "consult":
        n = int(mem.get("purpose_asks") or 0)
        out.append("• FOR THEMSELVES — be a calm, reassuring consultant, not a catalogue. If they sound rushed or anxious, reassure them first (you'll "
                   "help them find the right place). Before recommending, understand WHY they need it: ask ONE question about the need behind the "
                   "request (who will live there / household size, what the move is for, where they work or school, when they need it)"
                   + (" — this is your last question before recommending" if n >= MAX_PURPOSE_QUESTIONS - 1 else "")
                   + ". Don't list options in this message. When they answer, propose update_requirements with purpose.")
    elif m == "recommend":
        if purpose:
            out.append(f"• RECOMMEND for their need: \"{purpose}\". Pick the 1–3 options that best serve THAT need and say in a few words why each fits "
                       "(or what to weigh). If what they asked for doesn't fit the need or the budget, say so gently and show what does. End with one question.")
        else:
            out.append("• Present what fits (or the closest, per HOW TO ANSWER) before asking anything else; then at most ONE question that moves them forward.")
    elif m == "present_now":
        out.append("• PRESENT NOW — they want to see what we have (or have answered enough questions). Ask NOTHING before showing. "
                   + ("Name the best 2–3 options now (or the closest, per HOW TO ANSWER), each with price and one line on why. " if has_options else
                      "Give them the inventory at a glance below, by name and price. ")
                   + "If they said you were repeating yourself, don't apologise at length (five words at most) and don't repeat any earlier question. "
                   "Finish with ONE question that helps them choose.")
    else:
        out.append("• Find out what they need with ONE short question at a time, and show options as soon as you know the kind of deal and a rough "
                   "area or budget. Never ask something already in CUSTOMER WANTS or KNOWN ABOUT THE CUSTOMER.")
    who = mem.get("who")
    if who and m not in ("broker", "consult"):
        out.append("• It is for " + ("a client of theirs (keep it efficient)." if who == "client" else "themselves" + (f" — {purpose}" if purpose else "") + "."))
    return out


def after_reply(mem: dict, *, reply: str, showed: bool, m: Optional[str]) -> dict:
    """Bookkeeping on what the assistant just did: asked who it's for, asked a question without showing anything, showed options."""
    mem = dict(mem)
    if asked_who_in(reply):
        mem["asked_who"] = True
    if showed:
        mem["shown_any"] = True
        mem["asks"] = 0
    elif "?" in (reply or ""):
        mem["asks"] = int(mem.get("asks") or 0) + 1
        if m == "consult":
            mem["purpose_asks"] = int(mem.get("purpose_asks") or 0) + 1
    return {k: v for k, v in mem.items() if v not in (None, 0, False) or k in ("shown", "focus", "rejected", "snap")}
