# Lead simulation: many customers asking for different properties at once

Generated with `scripts/simulate_leads.py` on 2026-12-07. Everything here is **in memory and invented**: a fictional agency ("Capital Homes
Abuja"), fictional estates, made-up customers. No production database, WhatsApp number, AI key or customer was touched.

```
python -m scripts.simulate_leads                                                   # 300 customers, 40 at a time
python -m scripts.simulate_leads --customers 1000 --concurrency 200 --scale 3      # a burst against 3x the stock
python -m scripts.simulate_leads --samples 10 --out sim.md                         # with sample conversations
```

## What it checks, and what it does not

Each customer sends one to three messages through the **real** message pipeline (the same code WhatsApp messages go through): a first
request, then a change such as "I can stretch to 80m" or "actually 5 bedrooms". The kinds of request are: fits exactly, under budget,
kind not sold in that area, too many bedrooms, area the agency does not cover, area nobody has heard of, vague, many matches, and the
request asked as a question ("do you have a duplex in Wuse?"). Customer 0 is always *"I'm looking for land in Kuje for 50 million"*.

For every message it checks:

| check | question |
|---|---|
| understanding | did the code pick up the kind, area, budget and bedrooms the customer gave? |
| honesty | is the number of exact matches given to the assistant the same as a separate brute-force search of the stock? |
| guidance | when nothing fits: is there a general picture (same area at a higher budget, the same within budget elsewhere, everything in the area by price band), and does it name **no** listing? |
| plenty | with many matches: a one-line summary plus a few *varied* options, never a wall of listings |
| size | does what the assistant is given stay bounded, whether an area has 8 listings or 400? |
| speed | time per message with many customers at once |

**Reply wording** comes from the AI model. The large runs use a stand-in model, which returns a placeholder, so they check everything
the code decides and gives the model. The wording was checked separately against the **real** model; see "Live model check" below.

## Results

| | start small | burst |
|---|---|---|
| customers / at once | 300 / 40 | 1,000 / 200 |
| messages | 526 | 1,801 |
| stock | 595 listings, 18 areas (8–144 per area) | 1,785 listings, 18 areas (22–421 per area) |
| understood: kind / area / budget / beds | 100% / 100% / 100% / 100% | 100% / 100% / 100% / 100% |
| exact-match count agrees with the brute-force search | 506 of 506 | 1,691 of 1,691 |
| "something fits" vs "nothing fits" agrees with what the customer meant | 383 of 383 | 1,311 of 1,311 |
| no exact match → given a general picture or a plain "nothing close" | 157 of 157 | 530 of 530 |
| listing names inside the general picture | 0 | 0 |
| 6+ matches → summary line, max 5 listings shown | 106 of 106 | 666 of 666 |
| search block size, max | 3.7k characters | 4.0k characters |
| property search time: median / 95th percentile | 25 ms / 79 ms | 61 ms / 214 ms |
| messages per second, one process | 17 | 7 |

Speed is **our code only**, on one laptop process, with the database and model in memory. In the burst, about 60% of that time was the
in-memory stand-in for the database doing work Postgres does in production. In production add the AI model's reply time (usually 1–4 s,
and it runs in parallel across customers) and the database round trips. A search reads only the asked-for area and the areas next to
it (median 44–98 records), not the whole catalogue.

## What the simulation found, and what was fixed

Every item below was a real behaviour of the engine before this run, caught by the checks above, and is now fixed and covered by a test
in `tests/test_recommendations.py`:

1. **Wrong kind offered as "close".** House *rentals* were offered as close matches for someone buying *land*. Kinds now belong to
   families (land / homes / commercial, from the real-estate preset; other trades have none and are unaffected); a different family is
   never close.
2. **Rent and sale mixed when the customer didn't say.** A ₦1.5m/year rental counted as "exact" for a ₦50m land budget. Now the search
   picks the market from the kind (land is only sold) or the budget, and tells the assistant which and why.
3. **Questions didn't count as requests.** "Do you have a duplex in Wuse?" didn't set the kind. Now it does.
4. **Unknown areas were dropped.** "Land in Idu" (an area with no records) quietly became "land anywhere", so other areas were shown as
   exact. The area is now kept, the assistant is told plainly that nothing is on file there, and is given the picture around it. Lowercase
   ("in mpape, under 50m") is recognised too, only inside a search and with a stop-list so "in cash" or "in installments" never count.
5. **"Nothing close" when the neighbours had stock.** An area known only as a neighbour (Kuchiyako, next to Kuje) now gets the picture of
   the areas around it.
6. **128 "close" options.** A listing that differs on three or more must-haves is no longer "close".
7. **Big catalogues cut short.** With more than 1,000 records in a category, an area search could miss listings (1,651 of 1,691). The
   database is now asked for the area first, so the area is read in full. When a list is still too long to read in full, the assistant
   is told "at least N" and never quotes a total.

## Live model check (real AI model, 7 December 2026)

Run with your OK:

```
GROQ_REASONING_EFFORT=low python -m scripts.simulate_leads --live-model --max-messages 30 --pace 30 --out live.md
```

The real model wrote every reply, through production's own providers, order and hedging, from the keys in `.env`. Everything else
was in memory, as above: invented agency, listings and customers, and nothing stored or sent. About 75 model calls in all: a
30-message run, a 12-message and a 3-message re-check after the fixes, and a few single calls to find out why the first run failed.

### What it found about production (yours to act on; see `docs/HANDOFF.md`)

1. **Groq allows 8,000 tokens a minute on this account.** One customer message is about 3,000 tokens (a ~2,800-token prompt plus the
   answer), so the assistant can answer only **about 2–3 messages a minute in total**, across every agency. The first run, at just 3
   customers at once, hit that limit, and most customers were handed to staff. **This is the real ceiling on "hundreds at once", not
   our code.** It needs a paid Groq tier (or another provider with higher limits).
2. **The backup, Gemini (`gemini-3.8-flash`), is not answering.** Every call returned "503: high demand" (one took 34 s to fail). In
   practice there is no backup.
3. **`GROQ_REASONING_EFFORT` is empty in `.env`,** so Groq thinks at "medium". That took 3.4–5.6 s per reply, close to the 8-second
   limit. With `low` it took 2.0–6.2 s (median 2.3–2.9 s) and the replies were as good. The run above used `low`.

### What it found in the code (all fixed, with tests)

1. **A server-wide freeze when the Gemini backup is first used.** Loading Google's library and creating its client took ~13 s on the
   main thread. It ran at the start-up check, or at the first backup call, and froze every chat for that long, so Groq's 8-second
   limit ran out and the customer was handed to staff. That is why the Kuje message (always the first one) failed in the first two
   runs. It now loads in a background thread (`hooze/llm/gateway.py`).
2. **A false "primary AI provider keeps failing" alert.** Whenever Groq took more than 2.5 s and still answered first, it logged "fallback
   used", which feeds that alert. Now only an actual fallback counts.
3. **The welcome asked what the customer had just said.** *"Welcome! Are you looking to rent or buy, and in which area?"* was sent to
   "I'm looking for land in Kuje for 50 million", right before the real answer. Now a first message that already asks for something gets
   the welcome's greeting only ("Welcome to Capital Homes Abuja! 🏡"). A plain "hello" still gets the whole welcome.
4. **"Nearby" used loosely.** The model called Gwagwalada "nearby" Gwarinpa, and areas "nearby" Idu and Dei-Dei, where we have no map at all.
   The search block now says which areas are *not* known to be near, and that "nearby" is only for areas marked so.
5. **Many matches got only questions.** With 22–55 duplexes on offer it asked "how many bedrooms?", then "terrace or semi-detached?",
   and said nothing about what was available. Now it opens with the picture: *"We have 55 duplexes in Gwarinpa within ₦95m–₦245m,
   mostly 3–4 bedrooms with security and many with pools"*, then two examples and one question.
6. **"Inspection request for *viewing*".** A booking the model called "viewing" now carries the property's own name.
7. **"Are you looking to buy the land?"** It asked this although land is only listed for sale. When the kind settles buy or rent, it is
   now told there is nothing to ask.

### Automatic checks on the replies

| check | 30-message run | re-checks (15 messages) |
|---|---|---|
| internal wording leaked (refs, "EXACT MATCH", …) | 0 | 0 |
| named a listing it wasn't given as a match | 0 (2 flagged, both the check's own mistake, since fixed) | 0 |
| quoted an amount that isn't in what it was given | 0 | 0 |
| shared a listing that wasn't among its matches | 0 | 0 |
| more than one question in a reply | 0 | 0 |
| no exact match → says so plainly (read by hand) | all | all but one (Jahi: went straight to the alternatives) |
| model time per reply | median 2.9 s, max 6.2 s | median about 2.4 s, max 5.5 s |
| reply length | median 266 characters | median about 300 characters |

### Replies from the real model (after the fixes)

**Customer:** Good evening. I'm looking for land in Kuje for 50 million
> Welcome to Capital Homes Abuja! 🏡
>
> We don't have land in Kuje at exactly ₦50 million. The closest options are:
> • Land in nearby Gwagwalada from ₦9.7 m to ₦38 m
> • Land in Kuje starting around ₦75 m (above your budget)
> Would you like to consider buying land in a nearby area or explore other price ranges?

**Customer:** Ok. I can stretch to 80,000,000 naira
> *(the two Kuje plots that now fit, with photos)* Great! We have two land options in Kuje within your budget: • *1500sqm Plot, Kuje
> Extension* – ₦75,000,000 • *500sqm Plot, Kuje Estate* – ₦78,000,000

**Customer:** pls i need duplex to purchase in gwarinpa, not more than ₦250,000,000.
> We have 55 duplexes in Gwarinpa within ₦95m‑₦245m, mostly 3‑4 bedrooms with security and many with pools.
> • *3‑Bed Semi‑Detached Duplex, Gwarinpa Gardens* – ₦210m, security
> • *4‑Bed Detached Duplex, Gwarinpa* – ₦197m, pool, bq, security, power
> Which bedroom count suits you best – 3 or 4 rooms?

**Customer:** Good afternoon sir, I dey find mini flat to rent for Idu, my budget na 3,500,000 naira per year.
> Sorry, we don't have any mini‑flats for rent in Idu within ₦3.5 million.
> We do have options in other areas: • Kubwa – 6 units starting from ₦600k • Kuje – 3 units starting from ₦700k • Gwarinpa – 3 units
> starting from ₦1.6m • Lugbe – 2 units starting from ₦600k. Which of these areas would you consider?

**Customer:** Hi! Looking to rent 7 bedroom terrace duplex around Life Camp, budget ₦17,000,000 yearly.
> We don't have a 7‑bedroom terrace duplex in Life Camp within ₦17 m/year at the moment.
> • There are terrace duplexes in Life Camp ₦8.3 m–₦13.6 m/year with 4–5 bedrooms.
> • Overall, Life Camp offers 10 rentals ₦4.4 m–₦24 m/year, ranging from 2‑bedroom flats to 5‑bedroom duplexes.
> Would you consider a terrace duplex with 4‑5 bedrooms, or explore other types within your budget?

**Customer:** Actually I need at least 2 bedrooms *(after a 1-bed flat in Dawaki for ₦1m/year)*
> I'm sorry, we don't have a 2‑bed flat in Dawaki within ₦1.1 million. • The closest is a 1‑bed flat at ₦1 million / year (security).
> • Another option is a 4‑bed bungalow at ₦1.2 million / year (power), which is slightly above budget.
> Would you consider the 1‑bed flat or the 4‑bed bungalow?

Still to watch, now that the fixes are in place:
- The model sometimes adds a small greeting of its own ("Good evening, Ngozi!") after the welcome.
- It sometimes blurs a "close" option's area ("4-bed flats in Kubwa, ₦60–64m", when the ₦64m one is in Gwarinpa).
- It re-sent a listing's photos when asked for "pictures of the first one" right after sending them.

None of these invents a fact, but they are worth a look in a future live check.

## Known limits

- An area typed in lowercase as **two** words ("in life camp") is not detected as an unknown place unless it is already on file (known areas
  are always detected, any case). Capitalised, it is.
- The live model check is small (about 40 model replies). It shows the kind of answers the model gives; it is not a statistical measure.
- Prices, areas and neighbours are invented. A real agency's "areas next to each other" come from its configuration
  (`inventory.nearby`); the agency portal has no screen for editing them yet, so today the operator sets them. Without them the
  engine still works, it just can't say "close to Kuje".

## Full report: 300 customers, 40 at once (with sample conversations)

Below is the script's own output. The blocks are exactly what the assistant was **given** for each message; the reply wording comes from the
AI model.

## Lead simulation — 300 customers, 526 messages, 40 at a time (seed 2026)

Stock: 595 listings (566 available) in 18 areas, from 8 to 144 per area (Gwarinpa 144, Kuje 24).

### Outcome of every message

- replied: 511
- greeted: 15
- photos sent (share_listing): 88 · inspection requests created: 32 · leads: 300

### Understanding: did the code read what the customer said?

| field | understood | of |
|---|---|---|
| category | 299 (100%) | 299 |
| kind | 300 (100%) | 300 |
| area | 313 (100%) | 313 |
| budget | 348 (100%) | 348 |
| beds | 97 (100%) | 97 |

### Honesty: exact matches given to the assistant vs an independent search of the stock

- same count: **506 of 506** messages (judged on what the code understood)
- end to end (on what the customer MEANT): 'something fits' / 'nothing fits' agrees in 383 of 383

### Guidance when nothing fits exactly

- no exact match: 157
- given a picture or a plain 'nothing close': 157
- expected 'higher budget' line: 73
-   ...present: 73
- expected 'other areas' line: 93
-   ...present : 93
- buy/rent not said: search narrowed to one market (and said so): 2
- listing names or refs inside the general picture: **0**

### Plenty of matches

- 6+ exact matches: 106
-   summary line present: 106
-   listings put in front of the model (max): 5
-   with 2+ kinds on offer: 67
-   ...and the four shown include 2+ kinds: 67

### Size of what the assistant is given (characters of the search block)

- all messages: median 1796, 95th percentile 3350, max 3700
- Dawaki (8 listings): max 3061
- Kuje (24 listings): max 3205
- Lugbe (38 listings): max 3285
- Maitama (40 listings): max 3510
- Gwarinpa (144 listings): max 3511

### Speed (this code only; database and AI model are in memory here)

- 526 messages in 31.0 s with 40 customers at once = 17 messages/s on one process
- per message, end to end through the pipeline: median 51 ms, 95th percentile 110 ms, max 1180 ms (includes waiting for the CPU behind the other customers)
- the property search itself (parse, match, rank, overview): median 24.6 ms, 95th percentile 79.4 ms, max 190.4 ms
- of all that time, the in-memory stand-in for the database took 14.4 s (46%); in production Postgres does that work and the time is network round trips instead
- records read per search: median 44, max 331 (only the asked-for area and the areas next to it are read)

### Sample conversations (what the assistant was GIVEN; the wording of its reply comes from the AI model)

#### under budget

**Customer:** Good evening. I'm looking for land in Kuje for 50 million
```
CUSTOMER WANTS: land · in Kuje · up to ₦50,000,000
Updated from their latest message: type=land, budget=50000000, area=kuje.
NOT SAID which of rent / sale / shortlet: searched SALE only, because land is only listed for sale. If it matters, check it lightly as you answer; don't hold the answer back for it.
MATCHES (0 exact, 2 close):
[L1] 300sqm Plot, Gwagwalada Hills — land for sale, Gwagwalada, Abuja — ₦38,000,000. CLOSE, NOT EXACT — it's in Gwagwalada, close to Kuje rather than in it. Facts: Size (sqm): 300. 300sqm Plot, Gwagwalada Hills. Good access road, close to shops. [1 photo/video file(s) on file]
[L2] 300sqm Plot, Gwagwalada — land for sale, Gwagwalada, Abuja — ₦9,700,000. CLOSE, NOT EXACT — it's in Gwagwalada, close to Kuje rather than in it. Facts: Size (sqm): 300. 300sqm Plot, Gwagwalada. Good access road, close to shops. [1 photo/video file(s) on file]
No EXACT match. If one CLOSE option above differs only a little, you may name it as the nearest option; otherwise lead with the general picture below.
WHAT IS AVAILABLE INSTEAD — computed from the live records. It is a GENERAL PICTURE: never name a listing, title or ref from it, and quote only these numbers:
• land in Kuje at a higher budget: 6 available, ₦75m–₦111m (the lowest is about 50% above their budget)
• land within ₦50m in other areas: Gwagwalada (nearby): 2, from ₦9.7m; Kubwa: 3, from ₦23m; Karu: 2, from ₦34m; Utako: 1, from ₦35m and 2 other areas
• everything available in Kuje: 16, ₦59m–₦181m, most ₦66m–₦159m, by budget:
   – ₦59m–₦70m · flat (3), bungalow (2) · 1–4 bedrooms · features: security (4 of 5)
   – ₦75m–₦132m · land (6), terrace duplex (2), flat (1) · 3 bedrooms
   – ₦159m–₦181m · semi-detached duplex (2) · 3–5 bedrooms · features: power (1 of 2)
```
**Customer:** Ok. I can stretch to 80,000,000 naira
```
CUSTOMER WANTS: land · in Kuje · up to ₦80,000,000
Updated from their latest message: budget=80000000.
NOT SAID which of rent / sale / shortlet: searched SALE only, because land is only listed for sale. If it matters, check it lightly as you answer; don't hold the answer back for it.
MATCHES (2 exact, 4 close):
[L1] 1500sqm Plot, Kuje Extension — land for sale, Kuje, Abuja — ₦75,000,000. EXACT MATCH for every must-have. Facts: Size (sqm): 1500. 1500sqm Plot, Kuje Extension. Good access road, close to shops. [1 photo/video file(s) on file]
[L2] 500sqm Plot, Kuje Estate — land for sale, Kuje, Abuja — ₦78,000,000. EXACT MATCH for every must-have. Facts: Size (sqm): 500. 500sqm Plot, Kuje Estate. Good access road, close to shops. [1 photo/video file(s) on file]
[L3] 2000sqm Plot, Kuje Hills — land for sale, Kuje, Abuja — ₦88,000,000. CLOSE, NOT EXACT — ₦88,000,000 is about 10% above the ₦80,000,000 budget. Facts: Size (sqm): 2000. 2000sqm Plot, Kuje Hills. Good access road, close to shops. [1 photo/video file(s) on file]
[L4] 300sqm Plot, Gwagwalada Hills — land for sale, Gwagwalada, Abuja — ₦38,000,000. CLOSE, NOT EXACT — it's in Gwagwalada, close to Kuje rather than in it. Facts: Size (sqm): 300. 300sqm Plot, Gwagwalada Hills. Good access road, close to shops. [1 photo/video file(s) on file]
[L5] 300sqm Plot, Gwagwalada — land for sale, Gwagwalada, Abuja — ₦9,700,000. CLOSE, NOT EXACT — it's in Gwagwalada, close to Kuje rather than in it. Facts: Size (sqm): 300. 300sqm Plot, Gwagwalada. Good access road, close to shops. [1 photo/video file(s) on file]
```

#### fits

**Customer:** Good evening. I'm looking to purchase apartment in Kubwa, my budget is 70 million.
```
CUSTOMER WANTS: sale · flat · in Kubwa · up to ₦70,000,000
Updated from their latest message: category=sale, type=flat, budget=70000000, area=kubwa.
MATCHES (5 exact, 12 close):
[L1] 2-Bed Flat, Kubwa Close — flat for sale, Kubwa, Abuja — ₦64,000,000. EXACT MATCH for every must-have. Facts: Bedrooms: 2; Features: security, power. 2-Bed Flat, Kubwa Close. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L2] 3-Bed Flat, Kubwa — flat for sale, Kubwa, Abuja — ₦48,000,000. EXACT MATCH for every must-have. Facts: Bedrooms: 3; Features: security, power. 3-Bed Flat, Kubwa. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L3] 1-Bed Flat, Kubwa — flat for sale, Kubwa, Abuja — ₦42,000,000. EXACT MATCH for every must-have. Facts: Bedrooms: 1. 1-Bed Flat, Kubwa. Good access road, close to shops. [1 photo/video file(s) on file]
[L4] 2-Bed Flat, Kubwa Extension — flat for sale, Kubwa, Abuja — ₦40,000,000. EXACT MATCH for every must-have. Facts: Bedrooms: 2; Features: power. 2-Bed Flat, Kubwa Extension. Good access road, close to shops. [1 photo/video file(s) on file]
[L5] 2-Bed Bungalow, Kubwa Gardens — bungalow for sale, Kubwa, Abuja — ₦51,000,000. CLOSE, NOT EXACT — it's a bungalow, not a flat. Facts: Bedrooms: 2; Features: security. 2-Bed Bungalow, Kubwa Gardens. Good access road, gated, close to shops. [1 photo/video file(s) on file]
```
**Customer:** Actually I need at least 5 bedrooms
```
CUSTOMER WANTS: sale · flat · at least 5 bedrooms · in Kubwa · up to ₦70,000,000
Updated from their latest message: bedrooms=5.
MATCHES (0 exact, 3 close):
[L1] 4-Bed Flat, Kubwa — flat for sale, Kubwa, Abuja — ₦60,000,000. CLOSE, NOT EXACT — 4 bedrooms (asked for 5+). Facts: Bedrooms: 4; Features: security. 4-Bed Flat, Kubwa. Good access road, gated, close to shops. [0 photo/video file(s) on file]
[L2] 4-Bed Bungalow, Kubwa Close — bungalow for sale, Kubwa, Abuja — ₦37,000,000. CLOSE, NOT EXACT — it's a bungalow, not a flat; 4 bedrooms (asked for 5+). Facts: Bedrooms: 4. 4-Bed Bungalow, Kubwa Close. Good access road, close to shops. [1 photo/video file(s) on file]
[L3] 4-Bed Flat, Gwarinpa Gardens — flat for sale, Gwarinpa, Abuja — ₦64,000,000. CLOSE, NOT EXACT — it's in Gwarinpa, close to Kubwa rather than in it; 4 bedrooms (asked for 5+). Facts: Bedrooms: 4; Features: security, power. 4-Bed Flat, Gwarinpa Gardens. Good access road, gated, close to shops. [1 photo/video file(s) on file]
No EXACT match. If one CLOSE option above differs only a little, you may name it as the nearest option; otherwise lead with the general picture below.
WHAT IS AVAILABLE INSTEAD — computed from the live records. It is a GENERAL PICTURE: never name a listing, title or ref from it, and quote only these numbers:
• flat in Kubwa within ₦70m without the bedrooms requirement: ₦40m–₦64m · 1–4 bedrooms · features: security (3 of 5), power (3 of 5)
• everything available in Kubwa: 20, ₦23m–₦193m, most ₦37m–₦114m, by budget:
   – ₦23m–₦29m · land (2)
   – ₦37m–₦85m, most ₦37m–₦76m · land (5), flat (5), bungalow (3) · 1–4 bedrooms · features: security (5 of 13), power (4 of 13)
   – ₦106m–₦193m · semi-detached duplex (3), terrace duplex (2) · 3–5 bedrooms · features: security (3 of 5), bq (2 of 5)
```

#### vague

**Customer:** Good morning
_(no property search for this message: greeted)_
**Customer:** I need a 2 bedroom flat to rent in Life Camp, my budget is 10m yearly
```
CUSTOMER WANTS: rent · flat · at least 2 bedrooms · in Life Camp · up to ₦10,000,000
Updated from their latest message: category=rent, type=flat, bedrooms=2, budget=10000000, area=life camp.
MATCHES (4 exact, 34 close):
[L1] 4-Bed Flat, Life Camp Gardens — flat for rent, Life Camp, Abuja — ₦9,700,000/year. EXACT MATCH for every must-have. Facts: Bedrooms: 4; Features: bq, security. 4-Bed Flat, Life Camp Gardens. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L2] 4-Bed Flat, Life Camp Hills — flat for rent, Life Camp, Abuja — ₦6,500,000/year. EXACT MATCH for every must-have. Facts: Bedrooms: 4; Features: pool, security, power. 4-Bed Flat, Life Camp Hills. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L3] 2-Bed Flat, Life Camp Hills — flat for rent, Life Camp, Abuja — ₦4,800,000/year. EXACT MATCH for every must-have. Facts: Bedrooms: 2; Features: security, power. 2-Bed Flat, Life Camp Hills. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L4] 3-Bed Flat, Life Camp Phase 2 — flat for rent, Life Camp, Abuja — ₦4,400,000/year. EXACT MATCH for every must-have. Facts: Bedrooms: 3; Features: security. 3-Bed Flat, Life Camp Phase 2. Good access road, gated, close to shops. [1 photo/video file(s) on file]
[L5] 5-Bed Terrace Duplex, Life Camp Phase 2 — terrace for rent, Life Camp, Abuja — ₦8,300,000/year. CLOSE, NOT EXACT — it's a terrace duplex, not a flat. Facts: Bedrooms: 5; Features: bq, power. 5-Bed Terrace Duplex, Life Camp Phase 2. Good access road, close to shops. [1 photo/video file(s) on file]
```

#### too many beds

**Customer:** Hi! Looking to purchase 7 bedroom semi detached duplex around Utako, budget N300m.
```
CUSTOMER WANTS: sale · semi-detached duplex · at least 7 bedrooms · in Utako · up to ₦300,000,000
Updated from their latest message: category=sale, type=semi-detached duplex, bedrooms=7, budget=300000000, area=utako.
MATCHES (0 exact, 1 close):
[L1] 6-Bed Detached Duplex, Utako Close — detached for sale, Utako, Abuja — ₦245,000,000. CLOSE, NOT EXACT — it's a detached duplex, not a semi-detached duplex; 6 bedrooms (asked for 7+). Facts: Bedrooms: 6; Features: bq, security. 6-Bed Detached Duplex, Utako Close. Good access road, gated, close to shops. [1 photo/video file(s) on file]
No EXACT match. If one CLOSE option above differs only a little, you may name it as the nearest option; otherwise lead with the general picture below.
WHAT IS AVAILABLE INSTEAD — computed from the live records. It is a GENERAL PICTURE: never name a listing, title or ref from it, and quote only these numbers:
• semi-detached duplex in Utako within ₦300m without the bedrooms requirement: ₦147m–₦225m · 3–5 bedrooms · features: power (1 of 3), security (1 of 3), bq (1 of 3), pool (1 of 3)
• everything available in Utako: 11, ₦35m–₦330m, most ₦65m–₦245m, by budget:
   – ₦35m–₦101m · land (3), flat (1), terrace duplex (1) · 1–3 bedrooms · features: security (2 of 5)
   – ₦147m–₦158m · semi-detached duplex (1), terrace duplex (1) · 3–4 bedrooms · features: pool (all), bq (1 of 2), security (1 of 2)
   – ₦205m–₦330m · semi-detached duplex (2), detached duplex (2) · 3–6 bedrooms · features: security (3 of 4), bq (2 of 4), power (1 of 4)
```

#### area unknown

**Customer:** Good afternoon sir, I dey find mini flat to rent for Idu, my budget na 3,500,000 naira per year.
```
CUSTOMER WANTS: rent · mini-flat · in Idu · up to ₦3,500,000
Updated from their latest message: category=rent, type=mini-flat, budget=3500000, area=idu.
AREA WITH NO RECORDS: they asked for "Idu", and no property on file is there (it may not be covered, or be spelled differently). Say so plainly, never suggest you have something there, and offer the picture below.
MATCHES: none. No available property meets these requirements — do not invent options.
WHAT IS AVAILABLE INSTEAD — computed from the live records. It is a GENERAL PICTURE: never name a listing, title or ref from it, and quote only these numbers:
• mini-flat within ₦3.5m in other areas: Kubwa: 6, from ₦600k; Kuje: 3, from ₦700k; Gwarinpa: 3, from ₦1.6m; Lugbe: 2, from ₦600k and 5 other areas
```

#### area not covered

**Customer:** Hello, I want to buy detached duplex in Kado for 70m.
```
CUSTOMER WANTS: sale · detached duplex · in Kado · up to ₦70,000,000
Updated from their latest message: category=sale, type=detached duplex, budget=70000000, area=kado.
MATCHES: none. No available property meets these requirements — do not invent options.
WHAT IS AVAILABLE INSTEAD — computed from the live records. It is a GENERAL PICTURE: never name a listing, title or ref from it, and quote only these numbers:
• detached duplex in other areas, at a higher budget: Gwarinpa (nearby): 14, from ₦158m; Life Camp (nearby): 2, from ₦485m; Jahi (nearby): 1, from ₦255m
• everything available in the areas around Kado (Gwarinpa, Jahi, Life Camp): 127, ₦46m–₦570m, most ₦78m–₦270m, by budget:
   – ₦46m–₦111m, most ₦58m–₦105m · flat (17), land (9), terrace duplex (9) and 2 other kinds · 1–5 bedrooms · features: security (23 of 42), power (17 of 42), bq (16 of 42)
   – ₦112m–₦355m, most ₦120m–₦300m · semi-detached duplex (25), terrace duplex (24), detached duplex (15) and 2 other kinds · 3–6 bedrooms · features: security (51 of 83), power (31 of 83), bq (27 of 83), pool (21 of 83)
   – ₦485m–₦570m · detached duplex (2) · 4 bedrooms · features: bq (all), security (all), pool (1 of 2), power (1 of 2)
```

