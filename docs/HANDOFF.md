# Hooze AI — handoff report

Branch `testing-sandbox`, 7 December 2026. Covers the "Full system improvement, intelligence, client portal & UI" work and the fourth round (uploads, calendar, recommendations, simulation).
The defect numbers (HZ-001 … HZ-038) refer to the audit's defect register, `docs/audit/MASTER_DEFECT_REGISTER.md`. The audit folder is kept on the
development computer only and is **not** in the repository, because the repository is public and the audit describes open weaknesses of the live system.

> **Before this goes live, these are yours to do** (I could not do them safely; see sections 5 and 12):
> 1. Back up the Supabase database, then apply `migrations/0012_returning_customers_and_hardening.sql` (0011 is already applied).
> 2. Then apply `migrations/0014_website_listings_feed.sql` (the website listings feed).
> 3. Optional, on its own afterwards: `migrations/0013_messages_tenant_time_index.sql`.
> 4. Make sure the API's `PUBLIC_BASE_URL` is its public https address: it is the address web developers are told to call.
> 5. Deploy the API and the web app from this branch.
> 6. Reconnect the real-estate WhatsApp number (it has been disconnected since the audit, HZ-006).
> 7. Set `GROQ_REASONING_EFFORT=low` in the API's environment. It is empty today, so Groq takes 3.4–5.6 s per reply against an 8-second
>    limit. With `low` it took a median of 2.3–2.9 s in the live check, and the replies read just as well.
> 8. **Raise the AI limits before more than a handful of customers write at once.** The Groq account allows 8,000 tokens a minute, which
>    is about 2–3 customer messages a minute across all agencies. A paid Groq tier, or another provider with higher limits, removes
>    that ceiling.
> 9. Fix the backup AI provider. `gemini-3.8-flash` answered every call in the live check with "503: high demand", so there is no working
>    backup today. `python -m scripts.llm_check --list-models` shows which models the key can use.

---

## 1. What I found

The full audit is in `docs/audit/` on the development computer (start with `EXECUTIVE_AUDIT_REPORT.md`). The problems that mattered most:

- **Wrong or unsafe answers to customers.** Internal notes and commission figures were shown to customers (HZ-003). Buyers were shown rentals and renters were shown sales (HZ-004). Area matching was by substring, so one area name matched inside another.
- **Slow replies.** The first AI provider (Gemini) failed about 95% of calls, and every message waited for it before trying Groq: p90 reply time was ~12 s (HZ-005).
- **Things that broke at scale.** Catalogues over 1,000 records failed to sync (HZ-001), and two listings with similar names crashed activation (HZ-002).
- **Conversation quality.** Pidgin and stretched greetings ("hiiii", "compliments of the season") were not recognised, so customers were greeted twice (HZ-011). The guard could leave a reply that was only an emoji (HZ-010). Qualification looped on "any" (HZ-012). The bot answered other businesses' auto-replies (HZ-016). "Request request" appeared in confirmations (HZ-027), and two questions were asked at once (HZ-028).
- **Hand-offs went unanswered.** Six chats were handed to a person; only one got a human reply within 24 hours (HZ-015).
- **Operations.** The live real-estate number is disconnected and the alert about it repeated 458 times (HZ-006, HZ-033). The unofficial WhatsApp bridge disconnects often (HZ-007).

Found during this work and fixed:

- Confirming an inspection moved the lead forward only when done in the agency portal, not from the operator console.
- "Saturday 11am" was worked out from the computer's clock instead of the system's own clock.
- The lead page showed "Unknown customer" in its title.
- Pop-up windows had no name for screen readers.
- The tour's dimmed background didn't paint in some browsers.
- Duplicate inspection requests were possible (HZ-026).

## 2. What was implemented

### Priority 1 — conversational intelligence (`hooze/capabilities/listings.py`)

- **Must-haves vs preferences.** What the customer insists on (rent or buy, area, budget ceiling, minimum bedrooms) is a hard filter. Preferences only rank the results. A rental is never offered to a buyer.
- **Honest partial matches.** When nothing matches exactly, the assistant says so plainly and lists close options with how each one differs ("in Ajah, not Lekki", "a terrace, not a flat"). If the model calls a close option "a perfect match", the code corrects it.
- **No invented facts.** The model only sees fields marked public. Internal notes and staff-only attributes never reach the model or the customer.
- **Contextual references.** "The second one", "how much is it", "does it have parking", "can I pay in instalments", "can I see it Saturday", "something bigger", "somewhere else" and "forget the first one" all resolve to the right listing.
- **Live availability.** Marking a property reserved, let or sold in the portal takes effect on the customer's next message.
- **Generic core.** The real-estate words (property, inspection, bedrooms, rent/sale) come from a preset (`hooze/config_engine/presets.py`), not the pipeline. Another industry is a new preset, with no code change.

### Audit fixes

| Fixed | What changed |
|---|---|
| HZ-001 | Knowledge sync pages through every record (no 1,000-row cap). |
| HZ-002 | Listing ids stay unique, and existing ids are kept as they are. |
| HZ-003 | Only public fields are shown to customers. |
| HZ-004 | Structured matching on rent/sale, area (whole words), budget and bedrooms. |
| HZ-005 | Groq is tried first; if no answer comes within 2.5 s, Gemini is asked as well and the first good answer wins. |
| HZ-008 | Permanent send errors (HTTP 4xx) are no longer retried 5 times. |
| HZ-010 | No emoji-only replies. |
| HZ-011 | Stretched and Pidgin greetings are recognised. |
| HZ-012 | "Any" is accepted as an answer. |
| HZ-014 | Inspections now have a date, a property, an agent and a lifecycle, managed in the portal. |
| HZ-015 | A hand-off makes the lead urgent and notifies the agency in the portal. |
| HZ-016 | Auto-replies from other businesses are ignored. |
| HZ-021 | A suspended client's API keys stop working. |
| HZ-025 | Database calls stay pinned to their own client. |
| HZ-026 | Asking again updates the existing inspection request instead of creating a second one. |
| HZ-027 | No more "request request". |
| HZ-028 | One question at a time. |

### Second round — the rest of the audit

**Returning customers (HZ-013).** A finished conversation no longer locks a customer out.

- A customer whose lead was won or lost, or whose visit is booked, and who comes back with a real enquiry, gets a **new lead**. Polite sign-offs ("ok thanks") don't open one. Before 0012 is applied, the old lead is reopened instead.
- A chat the team took over goes back to the assistant when the team has said nothing for **24 hours** and the customer writes again. Agencies change this in **Settings → Hand-off** (0 = never).
- When a contact moves to a different business on the same number, the old requirements and summary are dropped, so nothing carries over.

**Listings.**

- "Semi-detached duplex" must be both words. A plain duplex is a close option ("listed as a duplex; it doesn't say semi-detached"), and a fully detached one is "a detached duplex, not a semi-detached duplex". Asking for just "a duplex" matches every kind.
- "Show me the Sangotedo one", "the one in Ajah", "the one with the BQ" and "the Ikate flat" pick that option from the ones shown. They no longer replace the area being searched. If two shown options fit ("the Ajah one"), the assistant asks which.
- "No duplex", "not a flat" and "I don't want a terrace" now rule a type out. Before, they were read as asking for it. Asking for that type again lifts the rule.
- An area named in a listing's title counts as its area ("…, Sangotedo"), unless the title says "near" or "off" it.

**Other audit fixes.**

| Fixed | What changed |
|---|---|
| HZ-017 | Each AI call records its tokens (input, output, cached, reasoning) and model. `GET /v1/tenants/{id}/usage` returns totals and a per-model breakdown under `llm_tokens`. |
| HZ-018 | Menus, catalogue seeding, the products list and the nudge sweep read every row in pages, so nothing stops at 1,000. |
| HZ-019 | The model gets a short guide to each intent label. `GET /v1/tenants/{id}/intents?days=7` shows the spread and flags it when one label takes 85% or more. |
| HZ-020 | If the semantic search fails, a keyword search over the same verified records answers instead of "lookup unavailable". Search embeddings are cached for an hour. |
| HZ-021 | API keys can expire (`expires_in_days` when creating one), and their last use is recorded. |
| HZ-022 | Listing and record text is fenced and cleaned before it reaches the prompt. |
| HZ-023 | Team documents (title deeds, survey plans, IDs) are stored in a private bucket, opened only through short-lived links, and never seen by the assistant or customers. In the portal: Properties → a property → Team documents. |
| HZ-024 | A receipt that fails to send after payment is retried (up to 10 times), then a person is alerted. |
| HZ-029 | Test chats and demo links don't create leads and don't alert the team. Once 0012 is applied, they aren't counted in the dashboard numbers either. |
| HZ-030 | The optional messages index is now its own migration, 0013. |
| HZ-031, HZ-032 | Dashboards poll every few seconds only while someone is using them; after 2 idle minutes they slow to every 30 seconds and refresh at once when the person comes back. Redis and Supabase clients are shared and closed on shutdown. |
| HZ-033, HZ-034 | Alerts about the same problem are grouped. The first alert comes at once, then reminders after 1 hour, 6 hours and every 24 hours, each saying how long it has lasted. When the WhatsApp number reconnects, a "Resolved" message is sent. Payment alerts are never delayed. |
| HZ-037 | Conversation summaries keep the latest fact, don't guess and leave out small talk. |
| HZ-038 | At start-up the server checks that the configured AI and embedding models answer. If one doesn't, the team is alerted with the likely cause (retired model name, rejected key). `LLM_STARTUP_CHECK=false` turns this off. |

### Third round — listings straight from the agency's website

The agency's web developer sends the agency's properties to Hooze from the website, so nobody types them in twice. Code: `hooze/portal/feed.py` (the rules), `hooze/api/ingest.py` (the HTTP routes), `hooze/media/fetch.py` (safe photo downloads). Developer guide: `docs/LISTINGS_WEBHOOK.md`; each agency downloads its own copy, with its own categories, types and details, from the portal.

- **Set-up.** An owner or admin opens **Properties → Website**, creates a key and downloads the developer guide, then sends both to their web developer. Hooze staff can do the same from the client's **Agency portal** tab in the console.
  - The key starts with `hzl_` and is shown once; only its hash is stored. At most 5 active keys per agency, and revoking one stops it at once.
  - The key works only on `/v1/ingest/...` and only for its own agency. It is not an API key and can't read conversations, customers or settings.
- **What the developer calls:**
  - `POST /v1/ingest/listings` with up to 200 listings: create or update, matched by the website's own `ref`. `?dry_run=true` checks without saving.
  - `DELETE /v1/ingest/listings/{ref}` takes one listing down.
  - `POST /v1/ingest/listings/complete` with every ref still on the site archives the website listings that are gone.
  - `GET /v1/ingest/listings/{ref}` reads back what Hooze holds, including each photo's state. Team-only details and internal notes are left out.
  - `GET /v1/ingest/ping` checks the key; `GET /v1/ingest/schema` returns the JSON Schema.
- **Accepting messy input.** Common field names are understood (`id`, `photos`, `amenities`…), and so are words like "for sale", "let", "under offer", "185m" and "per annum". HTML is removed. "Semi-detached duplex" is kept whole, so a customer asking for either word finds it. An unknown field gets a "did you mean…?" warning. Each listing is answered separately (`created`, `updated`, `unchanged`, `skipped` or `failed` with reasons), so one bad listing doesn't block the rest.
- **Keeping the agency's data safe:**
  - Nothing is ever deleted: taken-down listings are archived, and sending one again brings it back.
  - A field the website leaves out keeps its value.
  - An older copy arriving late (by `updated_at`) is skipped.
  - A status the team sets in Hooze (e.g. "sold") stays until the website's own status for that listing changes. A nightly re-send of a stale "available" can't put a sold property back on offer.
  - The "complete" list never touches listings typed in Hooze. It refuses an empty list, and refuses a list that would archive more than half of the website's listings (more than 20) unless `?force=true`, because that usually means one page of refs was sent instead of all of them.
  - `Idempotency-Key` makes retries safe. Each key is limited to 60 requests a minute and 5 MB per request.
- **Photos** are downloaded after the answer is sent, re-encoded without metadata, and kept in Hooze's own storage.
  - Only public `https` addresses are fetched. Every redirect is checked again and private or internal addresses are refused, so a "photo" can't make the server read its own network.
  - A broken link is recorded once and not downloaded again; a temporary failure is retried on the next 3 deliveries.
  - Until a copy exists, the website's own link is used.
- **The agency sees every delivery** (the last 30 days) in the Website panel: counts, each failed listing with its reason, warnings, and photos that couldn't be used. Refused requests are listed too, with the reason.
- **Found and fixed along the way:**
  - The photo clean-up read only the first 1,000 products. A photo used by product 1,001 or later could have been deleted as unused, and listing photos weren't protected at all. It now reads every row, listings included.
  - Editing a listing in the portal no longer loses the "came from the website" mark on its photos, which would have made the next delivery download them again and show them twice.
  - Sharing a listing now skips photos with no link before picking the 4 to send, so a failed photo can't take a slot.

### Fourth round — uploads, calendar, a recommendation engine, and a 1,000-customer simulation

No new migration this round: everything uses existing tables and columns. E-mail (invites, password resets, notifications) was left out on
purpose and written up for later in `docs/EMAIL_DELIVERY_PLAN.md`.

- **Photos and videos from the phone or computer** (`POST /v1/portal/listings/media`). Before this, photos were typed-in links: nothing was
  checked, nothing was resized, the GPS position inside phone photos went out to customers, and a broken or private link only showed
  up when a customer got no picture. Now:
  - the file's own bytes decide what it is, not its name;
  - photos are turned upright, shrunk to 1,600 px and stripped of their metadata. On the demo, a 46 KB photo was stored as 20 KB;
  - MP4 videos up to 16 MB (WhatsApp's limit) are checked but not re-encoded;
  - files go into the agency's own folder, and the upload runs in a worker thread so it never slows the chats;
  - a file uploaded but never saved on a listing is removed by the media clean-up.
- **Inspections calendar.** Inspections now has a List / Calendar switch (`GET /v1/portal/inspections/calendar`). A month at a
  glance shows confirmed visits on their date and time, and waiting requests, dashed, on the date the customer suggested. There is
  an "Only mine" switch, on by default for agents. A request is never shown as if it were a confirmed visit, and cancelled or declined
  inspections are left off.
- **New listing fits an old lead** (`hooze/portal/matching.py`). When a listing is added, imported, sent by the website or comes back on the
  market, the agent who owns each open lead it fits *exactly* gets one portal notification. Never twice for the same lead and listing,
  never for one the customer already saw or turned down, and the customer is never messaged automatically.
- **Reply target for taken-over chats** (`hooze/portal/reply_watch.py`). When the team takes a chat over and then leaves the customer waiting
  past the agency's target (30 minutes by default; Settings offers 10 minutes to 2 hours, or off), the team is told once per wait: in the
  portal and on the staff alert numbers. It runs in the maintenance loop with one query for all agencies.
- **Excel import** (`hooze/portal/xlsx.py`, standard library only). Properties → Import takes an `.xlsx` directly, not only CSV.
  - Guarded against zip bombs (sizes checked before unzipping), XML entity tricks, and sheets too large to read.
  - Column matching now recognises headings in any order, in short forms and in plurals, and a choice made on screen always wins.
- **WhatsApp link in the portal.** Owners and admins see whether the agency's number is connected (checked every two minutes) and can
  re-link it with a QR code themselves (`/v1/portal/whatsapp`). No key or secret ever reaches the browser.
- **Recommendation engine** (`hooze/capabilities/recommend.py`, plus changes in `listings.py`). This is the "land in Kuje for ₦50m"
  case. When nothing fits exactly, the assistant is given a **general picture built from the live records** and told never to name
  a listing from it:
  - the same in the area at a higher budget ("6 plots, ₦75m–₦111m, about 50% above");
  - the same within budget in other areas, neighbours first;
  - everything in the area, grouped into price bands that split at the natural gaps, with kinds, bedroom ranges and features per band.

  With many matches (the 10–50–100+ case) the assistant gets a one-line summary and at most 5 listings, chosen to vary kind and price
  rather than five near-copies. The search block stays under ~4,000 characters whether an area has 8 listings or 400. Other changes:
  - kinds belong to families (land / homes / commercial), so a house is never offered as "close" to a plot;
  - when buy or rent isn't said, it is inferred from the kind or the budget, and the assistant is told which and why;
  - "do you have a duplex in Wuse?" counts as a search;
  - an area with no records is kept and said plainly, instead of quietly searching everywhere. Lowercase ("in mpape") counts too, but
    only inside a search;
  - a listing three or more must-haves away is no longer "close";
  - the search reads the asked-for area first, so big catalogues aren't cut short at 1,000 records. When a list is still too long to
    read whole, the assistant is told "at least N" and never quotes a total.
- **Lead simulation** (`scripts/simulate_leads.py`; results in `docs/SIMULATION_LEADS.md`). Hundreds of invented customers ask an invented
  agency for different properties at the same time, through the real pipeline, entirely in memory. Results:
  - every message's exact-match count agrees with a separate brute-force search;
  - kind, area, budget and bedrooms were understood 100%;
  - every "nothing fits" got a general picture, with no listing named in it;
  - it held up at 200 customers at once against 1,785 listings.

  It found seven real engine bugs, all fixed (listed in the report).
- **Live model check** (with your OK; `--live-model` in the same script). The real model wrote about 40 replies to invented customers,
  everything else in memory. The replies were honest and natural, and none invented a price or named a listing it wasn't given. It
  also found the three production limits listed at the top (items 7–9), plus seven problems in the code, all fixed with tests:
  - **A server-wide freeze when the Gemini backup is first used.** Google's library took ~13 s to load on the main thread, at the
    start-up check or the first backup call. It now loads in a background thread.
  - **A false "primary AI provider keeps failing" alert** whenever Groq was slower than 2.5 s but still answered first.
  - **The welcome re-asked what the customer had just said.** "Are you looking to rent or buy?" went to someone who had asked for land
    in Kuje. A first message that already asks for something now gets the welcome's greeting only (`guards.welcome_for_a_request`).
  - **"Nearby" was used for areas that aren't.**
  - **With many matches it asked only questions** and said nothing about what was available.
  - **"Inspection request for *viewing*"** instead of the property's name.
  - **"Are you looking to buy the land?"** although land is only listed for sale.
- **Engineering:**
  - Each portal and console page now loads as its own file. The main file is 306 kB, down from 771 kB.
  - The demo server has a `/demo/reset` route, and every UI test file starts from fresh demo data, so one file can't decide whether
    another passes (HZ-036).
  - A GitHub Actions workflow (`.github/workflows/ci.yml`) runs the backend tests, the type check, the UI tests and the build on
    every push to `testing-sandbox` or `main` and on every pull request. It has no secrets and read-only permissions.
- **Planned, not built:**
  - voice notes in Hausa, Yoruba, Igbo and Pidgin: `docs/VOICE_NOTES_PLAN.md`;
  - e-mail: `docs/EMAIL_DELIVERY_PLAN.md`;
  - the evaluation harness was left for later, as you decided.

### Priority 2 — agency portal (`/portal`)

- **Sign-in.** E-mail and password per team member, stored with scrypt. Five wrong attempts lock the account for 15 minutes. Idle sessions expire. Error messages never reveal whether an e-mail has an account.
- **Roles, enforced on the server** (`hooze/portal/perms.py`).
  - Owner: everything.
  - Admin: everything except managing owners.
  - Agent: works their own and unassigned leads and inspections, replies in chats, and can change a property's availability. Can't add or edit listings, assign others, invite staff or change settings.
  - Viewer: read only.
- **Tenant isolation.** Every query is scoped to the signed-in agency on the server. A test proves one agency can't see or change another's data.
- **Pages:**
  - **Overview:** real numbers only, each one opening its list.
  - **Properties:** search, filters, add or edit, CSV import, availability buttons, internal notes.
  - **Leads:** what each customer wants, written by the assistant. Stage, priority, assignment, follow-ups, notes and activity.
  - **Conversations:** read chats, reply as the agency (this pauses the assistant), hand back.
  - **Inspections:** confirm, reschedule, cancel, decline, mark done or no-show. Double bookings are refused, and the customer is told on WhatsApp.
  - **Agents:** invite with a one-time link, edit roles, deactivate, reset links.
  - **Availability:** inspection hours, slot length, holidays, closures, who's away.
  - **Notifications.**
  - **Settings:** profile, password, notification mutes, tour replay, hand-off contact, auto-assign, activity log.
- **Operator side.** In the operator console, each client has an "Agency portal" tab: create the owner's account, get invite or reset links, and switch the client to live listings.

### Priority 3 — first-login tour

- Steps: Welcome, Overview, Properties, Leads, Inspections, Agents, Availability, Settings. Steps a role can't use are left out or reworded, and Inspections is hidden if bookings are off.
- Each step opens its page and points at the right menu item, in the sidebar on a computer or the bottom bar on a phone.
- Continue, Back, Skip (or Esc), arrow keys, Finish.
- Progress is saved per person on the server, so it resumes where it was left and never starts again on its own. It can be replayed from Settings.

### Priority 4 — redesign

- **Logo.** Cut from the supplied logo into a mark, a wordmark and the full logo with nothing stretched (`ui/public/brand/`). Used for the favicon, the phone home-screen icon, the sidebar, sign-in, the loading screen and the phone header.
- **Loading screen.** "HOOZE AI", "Builders of the 1%.", "Preparing your workspace…". It shows only while data actually loads, and its animation is turned off for people who prefer reduced motion.
- **Sign-in page.** One page with two tabs, "Agency team" and "Hooze platform". It has a show/hide password button, "Forgot password", field validation, and loading and error states.
- **Colour and themes.** Gold and charcoal palette taken from the logo, with light, dark and automatic themes.
- **Phone-first portal.** Bottom navigation plus a "More" sheet, and tables become cards.

## 3. What was preserved

- The WhatsApp assistant, the Evolution integration, food ordering, Paystack payments, digital delivery, the public demo page (`/try/…`), the test chat and the whole operator console all work as before. Every earlier test still passes.
- No existing database column was dropped or renamed, and no row is deleted. The only existing rows 0012 writes to are paid orders, and only their new `receipt_sent_at` column.
- If migration 0011 is not applied, the portal answers "migration not applied" and everything else keeps working.

## 4. Architecture changes

- **New backend modules:**
  - `hooze/api/portal.py`: portal routes, plus the platform routes that create agency users and enable listings.
  - `hooze/portal/`: auth, permissions and shared services.
  - `hooze/capabilities/listings.py`: live listings and matching.
  - `hooze/capabilities/leads.py`: leads from conversations.
  - `hooze/config_engine/presets.py`: industry presets.
- **Booking capability:**
  - `schedule()` confirms with conflict checks, through a database function.
  - Every confirmation, from the portal or the operator console, moves the lead to "scheduled".
  - Requests are de-duplicated.
- **AI gateway.** Hedged calls (`LLM_HEDGE_AFTER_SECONDS`): if the first provider is slow, the next one is asked too, the first good answer wins, and the other request is cancelled.
- **Web app** (`ui/`):
  - One app with three entry points: `/portal/*` (agency), `/accept-invite` and `/reset-password` (one-time links), and everything else (operator console).
  - New folders: `ui/src/portal/`, `ui/src/auth/`, `ui/src/brand/`.
  - Portal sessions use a Bearer token, kept in the browser tab, or kept longer with "Keep me signed in".
- **Demo server.** `scripts/demo_server.py` now also seeds "Lagos Homes & Co": one account per role and conversations run through the real pipeline.

## 5. Migrations

- `migrations/0011_agency_portal.sql` only adds things:
  - new tables: agency users, sessions, one-time tokens, listings, leads, lead events, agency settings, audit log, notifications;
  - new nullable columns on `bookings`;
  - a wider `bookings.status` check that adds `completed` and `no_show` (every old value is still allowed);
  - two database functions;
  - row-level security turned on, so only the API can read the new tables.
- Rollback: `migrations/0011_agency_portal.down.sql` removes only what 0011 created.

**How to apply (production):**

1. Take a backup and check that it restores: Supabase → Database → Backups, or `pg_dump --format=custom`.
2. Paste `0011_agency_portal.sql` into the Supabase SQL editor and run it. It runs as one transaction. (Done.)
3. Deploy the new API and web app.
4. For each real-estate client that should read live listings: open the client in the operator console, go to the **Agency portal** tab and click **Switch on live listings**. This copies their current offerings into Properties and activates a new configuration version; the old one stays in history for rollback.

I did **not** run any migration: the local `.env` points at production.

**Migration 0012** (`migrations/0012_returning_customers_and_hardening.sql`, one transaction). No row is deleted, and no existing column is dropped or renamed.

- **Leads:** "one lead per customer, ever" becomes "one *open* lead per customer", so a returning customer can get a new lead. Every row the old rule accepted, the new one accepts.
- **Orders:** new `receipt_sent_at` and `receipt_attempts` columns. Orders already paid are marked as receipted, so no old receipt is sent again. The orders timestamp trigger is paused for that one statement, so no existing `updated_at` changes.
- **API keys:** new `expires_at` and `last_used_at` columns, empty for existing keys (they never expire).
- **New table** `listing_documents` for team documents, with row-level security on.
- **Stats functions** `tenant_stats` and `platform_conversation_counts`: same output, without test chats.

How to apply:

1. Take a backup and check that it restores.
2. Paste `0012_returning_customers_and_hardening.sql` into the Supabase SQL editor and run it.
3. Optional, afterwards and **on its own**: `0013_messages_tenant_time_index.sql`. It builds the index without blocking messages, but Postgres won't run it inside a transaction, so run that file alone. If it is interrupted, run its `.down.sql`, then run it again.

The code works with or without 0012, so deploy order doesn't matter. Without it: team documents answer "migration 0012 not applied", receipts are sent once as before, a returning customer's old lead is reopened instead of a new one being created, and keys don't expire.

**Rollback:** `0012_returning_customers_and_hardening.down.sql`. Read its header first.

- It **refuses to run** (and changes nothing) if any customer already has more than one lead, because the old rule can't come back without deleting leads.
- It deletes the list of team documents. The files stay in the private bucket.
- It drops the receipt and key-expiry columns.

**Migration 0014** (`migrations/0014_website_listings_feed.sql`, one transaction; needs 0011, independent of 0012 and 0013). No row is deleted, and no existing column is dropped or renamed.

- **Listings:** three new columns.
  - `source`: `portal` for every existing listing, `website` for listings the feed sends.
  - `source_updated_at`: when the website says the listing last changed.
  - `source_status`: the status the website sent last.
  - Adding them doesn't rewrite the table.
- **New tables:** `listing_feed_keys` (key hashes only) and `listing_feed_log` (the delivery history, trimmed to 30 days by the app). Row-level security is on, as for every table.

How to apply: take a backup, then paste the file into the Supabase SQL editor and run it. The code works without it: the Website panel and the feed answer "migration 0014 not applied", and nothing else changes.

**Rollback:** `0014_website_listings_feed.down.sql`. Read its header first. It drops both tables, so every website key stops working and the history is lost, and it drops the three columns. No listing is deleted, but Hooze forgets which listings came from the website.

## 6. Tests and results (all run on 7 Dec 2026)

| Suite | Command | Result |
|---|---|---|
| Backend | `PYTHONUTF8=1 python -m pytest -q` | **672 passed** |
| Web app | `cd ui && HOOZE_PYTHON=python npx vitest run` | **66 passed** (10 files) |
| Typecheck | `cd ui && npx tsc --noEmit` | clean |
| Build | `cd ui && npm run build` | builds; one file per page, the largest 306 kB |
| Lead simulation | `python -m scripts.simulate_leads` | see `docs/SIMULATION_LEADS.md` |

- **Fourth round, new tests:**
  - `tests/test_portal_round4.py` (10): uploads cleaned and resized; the calendar's range and waiting requests; new listings that fit open
    leads (from the portal and from the website), once only and never to the customer; the reply-target reminder and its maintenance run;
    Excel files read, refused when unsafe, managers only; the WhatsApp link without secrets.
  - `tests/test_recommendations.py` (18): the Kuje case, summaries and variety, price bands, bounded size, families, buy or rent inferred,
    questions as searches, unknown areas (capitalised and lowercase), neighbours, "close" limits, reading past 1,000 records, filter safety.
  - `ui/tests/listingColumns.test.ts`: spreadsheet headings in any order, short forms, and the on-screen choice winning.

  Checked by hand on the demo server: the calendar, a photo upload, an Excel import, re-linking WhatsApp and the reply-target setting.
- **Third round, new tests:** `tests/test_listings_feed.py` (21):
  - keys: shown once, hash only, managers only, at most 5, revoked at once;
  - the key opens nothing else and no other agency;
  - a website listing reaching the assistant through its type;
  - merge, null, unchanged and late copies; per-listing errors and hints; dry runs;
  - the team's "sold" against the website's status; portal edits not duplicating photos;
  - photo copying: private addresses, redirects, 404s, retries, no storage;
  - take-down and coming back; the "complete" list and its safety refusals;
  - idempotent retries, the rate limit, schema and ping, the platform set-up, agencies without listings, and running before migration 0014;
  - the clean-up reading past 1,000 rows.

  Checked by hand on the demo server: create a key, send listings with it, and read the history in the portal's Website panel.
- **Second round, new tests:**
  - `tests/test_returning_customers.py`: new leads for returning customers, the 24-hour hand-back, sign-offs that don't reopen a chat.
  - `tests/test_ai_hardening.py`: token counts, 1,050-item menus and nudge sweeps, intent labels, the embedding cache, summaries, a contact changing business, and the start-up model check.
  - `tests/test_security_fixes.py`: key expiry, private team documents, and listing text that tries to steer the AI.
  - Additions to `tests/test_digital_products.py`: receipt retries, then a person after ten failed tries.
  - `tests/test_shared_clients.py`: shared Redis and Supabase clients.
  - `tests/test_listings_intelligence.py` (now 14): semi-detached duplex matching, "no duplex", "the Sangotedo one", "the Ajah one" with two options, and areas named in titles.
  - Additions to `tests/test_alerts.py` (back-off and the "Resolved" message) and `tests/test_modes_and_demo.py` (test chats).
  - `ui/tests/poll.test.ts`: dashboards slowing down when idle.

- **New backend tests:**
  - `tests/test_portal.py` (19): sign-in, lockout, idle expiry, suspension, roles, tenant isolation, listings, leads, hand-off, inspections with conflicts, holidays and hours, the lead moving forward whoever confirms, invite and reset links working once, onboarding, overview counts, and the missing-migration answer.
  - `tests/test_listings_intelligence.py` (9).
  - `tests/test_audit_fixes.py`.
  - Two new tests in `tests/test_capabilities.py`: duplicate requests (HZ-026), and the suggested time following the system's clock.
- **New web app tests:** `ui/tests/portal.test.tsx` (8), run against the real API. They cover sign-in and its mistakes, the tour (resume, finish, replay, Esc), overview numbers, property availability, lead notes, confirming an inspection, viewer restrictions, and inviting a new agent through to their first sign-in.
- **Manual check in a browser** at desktop (1366 px), tablet (768 px) and phone (375 px), in light and dark themes. Pages checked: sign-in, loading screen, tour, overview, leads, lead page, conversations, inspections, properties, agents, availability, the "More" sheet, and the operator console with its Agency portal tab.

## 7. Known bugs and limits

- **Password resets aren't e-mailed.** "Forgot password" alerts the agency's owner and admins, who create a reset link from Agents (or Hooze does it from the operator console). Nothing is sent by e-mail; there is no e-mail service yet.
- **The demo's clock is fixed at September 2026**, so the demo shows "73d ago" and similar. The real server uses the real clock.
- **One test server is shared** by the web-app tests, but each test file now resets it to the seeded data first (HZ-036).
- **API key revocation can take up to a minute in two cases.** Keys are cached for 60 seconds per server. Revoking a key from the console, or suspending a client, takes effect at once on that server. A key deleted straight in the database, or revoked while a second API server is running, keeps working on the other server for up to 60 seconds.
- **Test chats are still stored** in the normal tables (HZ-029). They are marked by their channel and left out of leads, alerts and numbers, but not deleted.
- **Customer photos stay in the public bucket** on purpose, since they are sent to customers. Only team documents are private (HZ-023).
- **Token totals cover calls made after this deploy.** Older usage rows have no token counts.
- **Website feed limits:**
  - The 60-requests-a-minute limit is counted per API server, so with two servers a key could make up to 120.
  - Photos are copied in the background. If the server restarts mid-copy, the unfinished photos keep the website's link and are copied on the next delivery.
  - The website's version of a field replaces an edit made in Hooze on the next delivery that sends that field. Status is the exception, as described above. The listing's edit form says so.
  - A photo host could in theory answer with a public address when checked and a private one a moment later. The https certificate check, the 20-second limit and the check that the file really is a photo make that impractical.
- **"The Ajah one" needs the option to have been shown.** It resolves among the last options the customer saw (up to 6). An option the assistant described without its title can't be picked this way, so the words are read as a search instead.
- **Recommendations and search:**
  - An unknown area typed in lowercase as two words ("in life camp") isn't recognised as an area with no records; capitalised, it is.
    Areas already on file are recognised in any case.
  - Which areas are next to each other comes from the agency's configuration (`inventory.nearby`). The portal has no screen to edit it
    yet, so Hooze sets it.
  - The large simulations check what the assistant is given. The wording was checked on about 40 real-model replies, which is a
    sample, not a measure. A few small habits remain: an extra "Good evening, Ngozi!" after the welcome, and blurring a close option's area.
- **Uploads:** videos must already be MP4 (a .mov is refused with a clear message), and they are not compressed.
- **Voice notes are English only** (see `docs/VOICE_NOTES_PLAN.md`).
- **AI capacity:** see items 7–9 at the top. Until the Groq limit is raised, a burst of customers is answered slowly: the queue retries,
  then hands over to staff.
- **Still open from the audit:** HZ-006, HZ-007, HZ-009 and HZ-035 (operations and configuration, yours to act on).

## 8. Incomplete features

- E-mail delivery: invites, resets and notifications are in the portal only. Plan: `docs/EMAIL_DELIVERY_PLAN.md`.
- Voice notes in Hausa, Yoruba, Igbo and Pidgin. Plan: `docs/VOICE_NOTES_PLAN.md`.
- An evaluation harness for reply wording (left for later, as you decided).
- A portal screen for which areas are next to each other.

## 9. How to access the portal

- **Address.** The same web app as the operator console, at `https://<your web app address>/portal`. The sign-in page opens on "Agency team".
- **Which API it uses.** `VITE_API_URL` at build time. Without it, people can enter a server address under **Connection** on the sign-in page.
- **Try it locally, with no live data:**

  ```powershell
  python -m scripts.demo_server
  ```

  ```powershell
  npm --prefix ui run dev
  ```

  Open `http://localhost:5173/portal` and sign in with `owner@lagoshomes.test` / `Owner-pass-2026`. The other demo roles are printed when the demo server starts. They are in-memory demo accounts only.

## 10. How to create an agency and onboard a client

1. In the operator console, go to **Clients → New client**, set it up with the real-estate configuration, connect WhatsApp and activate it (the same flow as before).
2. Open the client and go to the **Agency portal** tab:
   - Create the **owner** account: name, e-mail, role "owner".
   - Copy the one-time invite link it shows and send it to them yourself (WhatsApp or e-mail). It works once and expires in 7 days.
   - Click **Switch on live listings**, so the assistant reads the agency's Properties page.
3. The owner opens the link, chooses a password, signs in and gets the tour. They can then invite the rest of their team.

## 11. How an agency admin manages staff and operations

- **Agents:**
  - **Invite someone** (choose owner, admin, agent or viewer) gives a one-time link to send.
  - **Edit** changes the role or availability, or deactivates the person, which signs them out everywhere at once.
  - **Reset password link** gives a new password link.
  - The last owner can't be removed, and nobody can change their own role.
- **Availability:** inspection hours per day, slot length, holidays, closures, and who's away. Inspections can't be booked on holidays or closed days. Outside the set hours they can only be booked by an owner or admin who ticks "Allow outside inspection hours".
- **Properties:** add, import a CSV, or mark available, reserved, let or sold. The assistant follows from the next message.
- **Properties → Website** (owners and admins): create a key for the web developer, download the developer guide, revoke keys, and see what the website sent.
- **Leads and Conversations:**
  - Assign leads, or let agents take unassigned ones.
  - Set priority and follow-ups, add notes.
  - Reply on WhatsApp from the portal; the assistant pauses for that customer until handed back.
- **Inspections:** confirm a time and an agent, and the customer is told on WhatsApp. Then reschedule, cancel, or mark done or no-show.
- **Settings:** the hand-off contact, auto-assigning new leads, and an activity log of who did what.

## 12. Environment and deployment changes

| Setting | Change |
|---|---|
| `LLM_PROVIDER_ORDER` | The default is now `groq,gemini`, because Groq answered 195 of 206 production calls (HZ-005). The local `.env` doesn't set it, so the new default applies. If the server's own environment sets `gemini,groq`, change it there. |
| `LLM_HEDGE_AFTER_SECONDS` | New, default `2.5`: no answer by then and the next provider is asked too. `0` turns it off. |
| `LLM_STARTUP_CHECK` | New, default `true`: at start-up, each configured model is asked one tiny question and a failure alerts the team. It never blocks start-up. `false` turns it off. |
| CORS | The API now also allows the `authorization` header, which the portal needs. No change needed if you use the defaults. |
| `VITE_API_URL` (web app build) | Set it to the API address so the portal finds it without the "Connection" field. |
| Web app hosting | `/portal`, `/accept-invite` and `/reset-password` must serve `index.html`. `ui/vercel.json` already does this for every path, so nothing changes on Vercel. |
| Database | Apply migration 0012, then 0014, then optionally 0013 on its own (section 5). |
| `PUBLIC_BASE_URL` | Must be the API's public https address: the Website panel and the developer guide tell web developers to call it. If it is empty, the address the request came in on is shown, which behind a proxy may be an internal one. |

No new Python or npm dependencies were added.
