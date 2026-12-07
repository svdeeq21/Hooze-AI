# E-mail delivery: plan for later

Status: **not built**. This is a design to pick up when e-mail is wanted. Nothing in the code sends e-mail today.

## How it works today (no e-mail)

| What | Today |
|---|---|
| Inviting a team member | An owner or admin creates the person under **Agents**. The portal shows a one-time invite link (7 days). They copy it and send it themselves, usually on WhatsApp. |
| Password reset | "Forgot password" never says whether the address has an account. If it does, the owners and admins get an in-portal notification. One of them makes a reset link (2 hours) under **Agents → Reset link** and sends it. Hooze staff can do the same from the operator console. |
| Notifications | Portal notifications (the bell): new lead, hand-off, inspection request or assignment, a new listing that matches a lead, a slow reply to a customer. Urgent items also go as WhatsApp messages to the agency's staff alert numbers. |

All of this works without e-mail. E-mail would only remove a manual step and reach people who are not looking at the portal.

## What e-mail should send (in order of value)

1. **Invites.** "You've been added to {agency} on Hooze." The message carries the one-time link. It goes out as soon as the owner or admin creates the account. The "copy link" option stays as a fallback.
2. **Password resets.** Self-service: the person asks and the link goes to that address only. The answer on screen stays the same whether or not the account exists. Admins keep the manual reset link.
3. **Notifications (opt-in per person).**
   - A daily digest: new leads, today's inspections, waiting requests.
   - Instant e-mails only for urgent things: a hand-off, or a customer waiting past the reply target.
   - Each person picks *instant / daily digest / off* in their own settings.
4. **Account security notices.** Your password was changed. Your account was locked after failed attempts. Your role changed.

## Design

### One outbox table, one worker

```
email_outbox
  id uuid pk, tenant_id uuid null, to_address text, template text, data jsonb,
  status text check (status in ('queued','sending','sent','failed','suppressed')),
  attempts int default 0, next_attempt_at timestamptz, provider_id text,
  last_error text, idempotency_key text unique, created_at, sent_at
```

- Request handlers never call the provider directly. They insert a row and return. A request never waits on e-mail, and a provider outage never breaks sign-up or reset.
- A worker runs inside the existing `Maintenance` loop:
  - it claims due rows with `update … set status='sending' where status='queued' and next_attempt_at <= now() … returning`, so two app instances never send the same message;
  - it sends, then marks the row `sent` or reschedules it with backoff (1 min, 5 min, 30 min, 2 h, then `failed`).
- `idempotency_key` (e.g. `invite:{user_id}:{token_id}`) stops double sends when a request is retried.
- Retention: delete `sent` rows after 30 days. Keep `failed` rows for 90 days.

### Provider adapter

- A small interface, the same pattern as `channels/` and `payments/`: `send(to, subject, html, text, headers) -> provider_id`.
- One HTTP implementation, plus a `MemoryEmail` fake for tests and the demo server. The demo must never send real mail.
- Candidates with plain HTTPS APIs (no SDK needed, httpx is already a dependency): Postmark, Resend, Amazon SES, Mailgun. Choose on deliverability to Nigerian inboxes (Gmail, Yahoo, corporate Microsoft 365) and on price at the expected volume. Test with real addresses before committing.
- Settings: `EMAIL_PROVIDER`, `EMAIL_API_KEY`, `EMAIL_FROM` (e.g. `Hooze <no-reply@mail.hooze…>`), `EMAIL_REPLY_TO`. With no provider set, e-mail stays off and the current manual flow is used. That is the default.
- The provider's bounce and complaint webhook marks addresses `suppressed`, and nothing more goes to them.

### Templates

- Plain-text and simple HTML versions, stored in code (`hooze/email/templates/`) and rendered with `string.Template` or a tiny renderer. No template engine dependency.
- The agency's name appears in the subject and body. The From address stays Hooze's sending domain: never spoof the agency's own domain.
- Every e-mail says who sent it, why the person is getting it, and (for notifications) how to turn it off.

### Security rules

- Links carry the same one-time tokens as today: invite 7 days, reset 2 hours. Tokens are never written to logs, the outbox `data` column, or error messages.
  - Store only the path pattern and token id. The worker builds the link from a short-lived token issued at send time.
  - Alternatively, encrypt the token with the existing `Vault`.
- Reset requests are rate-limited per address and per IP: at most 3 per hour per address.
- On-screen answers stay identical whether or not the address exists.
- Agency data in e-mails is minimal: no customer phone numbers or messages in notification e-mails, only "you have 3 new leads" plus a portal link.
- SPF, DKIM and DMARC are set up on the sending domain before go-live.

### Notification preferences

- `agency_users.email_prefs jsonb`, e.g. `{"digest": "daily", "urgent": true}`. Changed in **Settings → Notifications** by each person for themself.
- The digest is built by the worker at 07:00 in the agency's time zone, from the same notifications table the portal uses. There is one source of truth: e-mail is just another way to read it.

### Migration (sketch, apply with a backup like the others)

- `create table email_outbox (…)` plus RLS deny-all, the same as the other tables.
- `alter table agency_users add column email_prefs jsonb not null default '{}'`.
- Down: drop the table and the column. No existing data is touched.

### Tests to write with it

- An invite queues exactly one e-mail, and a retried request does not queue a second.
- A reset for an unknown address queues nothing, and the response is identical.
- The worker retries with backoff, stops at the limit, and never sends a `suppressed` address.
- A provider outage leaves rows queued and every request path still succeeds.
- The demo server and tests only ever use the memory fake.

## Rollout

1. Pick and verify the provider and sending domain (DNS records).
2. Build the outbox, worker and fake, behind `EMAIL_PROVIDER` unset = off.
3. Turn on invites only, for one agency. Check that they land in the inbox and not in spam.
4. Turn on resets, then digests.
