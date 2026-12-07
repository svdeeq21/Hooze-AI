-- 0014: the website feed. An agency's web developer sends Hooze the agency's properties straight from the website (POST /v1/ingest/listings),
-- so nobody re-types listings. See docs/LISTINGS_WEBHOOK.md.
--
-- NO ROW IS DELETED and no existing column is dropped or renamed. What changes:
--   * listings: three new columns.
--       source            where the listing is managed: 'portal' (typed in, the default for every existing row), 'import' (CSV) or
--                         'website' (the feed). Only website listings can be retired by the feed's "complete list" call.
--       source_updated_at when the website says the listing last changed. An older copy arriving late never overwrites a newer one.
--       source_status     the status the website sent last time. A status the agency's team set in Hooze (e.g. "sold") is kept until
--                         the website's own status for that listing changes.
--   * listing_feed_keys: the website keys. Only a SHA-256 hash is stored; the key itself is shown once. A key can only send listings for
--     its own agency: it does not work anywhere else in the API.
--   * listing_feed_log: one row per delivery (counts, per-listing errors), shown to the agency so they and their developer can see what
--     arrived. Rows older than 30 days are removed by the app. It also makes retries safe (Idempotency-Key).
--
-- BEFORE RUNNING (production): take a backup, then run this file in ONE transaction (the Supabase SQL editor does).
-- The code tolerates it being absent: the website feed answers "migration 0014 not applied" and nothing else changes.
-- Rollback: 0014_website_listings_feed.down.sql (read its header first).

begin;

-- ───────────────────────── listings: where each one is managed ─────────────────────────
alter table listings add column if not exists source text not null default 'portal';
alter table listings drop constraint if exists listings_source_check;
alter table listings add constraint listings_source_check check (source in ('portal', 'import', 'website'));
alter table listings add column if not exists source_updated_at timestamptz;
alter table listings add column if not exists source_status text;     -- the status the website sent last time (a team's "sold" is kept until it changes)
create index if not exists listings_source_idx on listings (tenant_id, source, status);

-- ───────────────────────── website keys ─────────────────────────
create table listing_feed_keys (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  key_hash text not null unique check (length(key_hash) = 64),       -- sha256 of the key; the key itself is never stored
  hint text not null default '',                                      -- its last 4 characters, to tell keys apart
  label text not null default 'Website' check (length(label) between 1 and 80),
  created_by text,                                                    -- 'platform' or the agency user's id
  created_at timestamptz not null default now(),
  last_used_at timestamptz,
  revoked_at timestamptz,
  unique (tenant_id, id)
);
create index if not exists listing_feed_keys_tenant_idx on listing_feed_keys (tenant_id, created_at desc);

-- ───────────────────────── deliveries ─────────────────────────
create table listing_feed_log (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  key_id uuid,
  action text not null check (action in ('upsert', 'delete', 'complete')),
  idempotency_key text check (idempotency_key is null or length(idempotency_key) between 1 and 200),
  request_hash text,
  dry_run boolean not null default false,
  status_code int not null,
  received int not null default 0,
  created int not null default 0,
  updated int not null default 0,
  unchanged int not null default 0,
  skipped int not null default 0,
  failed int not null default 0,
  archived int not null default 0,
  errors jsonb not null default '[]',
  response jsonb,
  created_at timestamptz not null default now(),
  unique (tenant_id, id)
);
create unique index if not exists listing_feed_log_idempotency on listing_feed_log (tenant_id, idempotency_key) where idempotency_key is not null;
create index if not exists listing_feed_log_tenant_idx on listing_feed_log (tenant_id, created_at desc);

-- ───────────────────────── RLS + privileges (same policy as 0001: only the API, with the service key, reads these) ─────────────────────────
alter table listing_feed_keys enable row level security;
alter table listing_feed_log enable row level security;
revoke all on listing_feed_keys from anon, authenticated;
revoke all on listing_feed_log from anon, authenticated;

commit;
