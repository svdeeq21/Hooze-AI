# Hooze AI — handoff report

Branch `testing-sandbox`, 7 December 2026. Covers the "Full system improvement, intelligence, client portal & UI" work.
The defect numbers (HZ-001 … HZ-038) refer to the audit's defect register, `docs/audit/MASTER_DEFECT_REGISTER.md`. The audit folder is kept on the
development computer only and is **not** in the repository, because the repository is public and the audit describes open weaknesses of the live system.

> **Before this goes live, three things are yours to do** (I could not do them safely; see sections 5 and 12):
> 1. Back up the Supabase database, then apply `migrations/0011_agency_portal.sql`.
> 2. Deploy the API and the web app from this branch.
> 3. Reconnect the real-estate WhatsApp number (it has been disconnected since the audit, HZ-006).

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
- No existing database column was dropped or renamed, and no existing row is changed by the migration.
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
2. Paste `0011_agency_portal.sql` into the Supabase SQL editor and run it. It runs as one transaction.
3. Optional (HZ-030): run separately, since it can't run inside a transaction:
   `create index concurrently if not exists messages_tenant_time_idx on messages (tenant_id, created_at);`
4. Deploy the new API and web app.
5. For each real-estate client that should read live listings: open the client in the operator console, go to the **Agency portal** tab and click **Switch on live listings**. This copies their current offerings into Properties and activates a new configuration version; the old one stays in history for rollback.

I did **not** run any migration: the local `.env` points at production.

## 6. Tests and results (all run on 7 Dec 2026)

| Suite | Command | Result |
|---|---|---|
| Backend | `PYTHONUTF8=1 python -m pytest -q` | **574 passed** |
| Web app | `cd ui && HOOZE_PYTHON=python npx vitest run` | **60 passed** (8 files) |
| Typecheck | `cd ui && npx tsc --noEmit` | clean |

- **New backend tests:**
  - `tests/test_portal.py` (19): sign-in, lockout, idle expiry, suspension, roles, tenant isolation, listings, leads, hand-off, inspections with conflicts, holidays and hours, the lead moving forward whoever confirms, invite and reset links working once, onboarding, overview counts, and the missing-migration answer.
  - `tests/test_listings_intelligence.py` (9).
  - `tests/test_audit_fixes.py`.
  - Two new tests in `tests/test_capabilities.py`: duplicate requests (HZ-026), and the suggested time following the system's clock.
- **New web app tests:** `ui/tests/portal.test.tsx` (8), run against the real API. They cover sign-in and its mistakes, the tour (resume, finish, replay, Esc), overview numbers, property availability, lead notes, confirming an inspection, viewer restrictions, and inviting a new agent through to their first sign-in.
- **Manual check in a browser** at desktop (1366 px), tablet (768 px) and phone (375 px), in light and dark themes. Pages checked: sign-in, loading screen, tour, overview, leads, lead page, conversations, inspections, properties, agents, availability, the "More" sheet, and the operator console with its Agency portal tab.

## 7. Known bugs and limits

- **Password resets aren't e-mailed.** "Forgot password" alerts the agency's owner and admins, who create a reset link from Agents (or Hooze does it from the operator console). Nothing is sent by e-mail; there is no e-mail service yet.
- **Agency admins can't reconnect WhatsApp** from the portal; Hooze staff do it from the operator console.
- **The demo's clock is fixed at September 2026**, so the demo shows "73d ago" and similar. The real server uses the real clock.
- **Large web app bundle:** the app loads as one 765 kB file (229 kB compressed). The build warns about it. Splitting the portal and the operator console into separate files would make the first load faster on phones.
- **One test server is shared:** the web-app tests share one demo server and run in order, so a test depends on the ones before it (HZ-036, documented in the test file).
- **Still open from the audit:**
  - HZ-006, HZ-007, HZ-009, HZ-035: operations and configuration, yours to act on.
  - HZ-013: a lost or booked customer can't re-enter the funnel.
  - HZ-017: no token accounting.
  - HZ-018: other selects can still be cut off at 1,000 rows.
  - HZ-019: intent labels are collapsed.
  - HZ-020: only one embedding provider.
  - HZ-022: listing text isn't fenced in the prompt.
  - HZ-023: the media bucket is public.
  - HZ-024: a receipt is lost if sending fails after payment.
  - HZ-029: test traffic is stored in production tables.
  - HZ-030: the optional index (see section 5).
  - HZ-031 to HZ-034: polling and alert noise.
  - HZ-037: the summary drifts.
  - HZ-038: no start-up model check.

  Each has a fix written up in the register.

## 8. Incomplete features

- E-mail delivery: invites, resets and notifications are in the portal only.
- In-portal WhatsApp connection management.
- Photo upload in Properties: photos are added as links today.
- A per-agent calendar view: inspections are a list, not a calendar.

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
| CORS | The API now also allows the `authorization` header, which the portal needs. No change needed if you use the defaults. |
| `VITE_API_URL` (web app build) | Set it to the API address so the portal finds it without the "Connection" field. |
| Web app hosting | `/portal`, `/accept-invite` and `/reset-password` must serve `index.html`. `ui/vercel.json` already does this for every path, so nothing changes on Vercel. |
| Database | Apply migration 0011 (section 5). |

No new Python or npm dependencies were added.
