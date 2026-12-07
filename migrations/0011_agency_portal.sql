-- 0011: agency portal — staff accounts, listings (inventory), leads, inspections scheduling, audit log, in-app notifications.
--
-- ADDITIVE ONLY. No existing row is updated or deleted; no existing column is dropped or renamed.
-- The one change to an existing object is the bookings.status CHECK constraint, which is REPLACED by a wider one
-- (it accepts every value the old one accepted, plus 'completed' and 'no_show'), and new nullable columns on bookings.
--
-- BEFORE RUNNING (production):
--   1. Take a backup and confirm it restores (Supabase dashboard -> Database -> Backups, or `pg_dump --format=custom`).
--   2. Run this file in ONE transaction (the SQL editor does), BEFORE deploying the code that uses it.
--      The code tolerates the migration being absent (portal endpoints answer 503 "migration 0011 not applied"; the
--      WhatsApp assistant keeps working exactly as before), so the order matters only for the new features.
--   3. Rollback: migrations/0011_agency_portal.down.sql (drops ONLY what this file created).
--
-- Tables are tenant-scoped with composite (tenant_id, id) foreign keys like every other tenant table, RLS is enabled
-- (deny-all: only the service role used by the API can read them), and anon/authenticated get nothing.

begin;

-- ───────────────────────── staff accounts ─────────────────────────
create table agency_users (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  email text not null check (email = lower(email) and position('@' in email) > 1),
  name text not null default '',
  phone text,
  role text not null default 'agent' check (role in ('owner','admin','agent','viewer')),
  password_hash text,                                    -- scrypt; NULL until the invite is accepted
  is_active boolean not null default true,
  is_available boolean not null default true,            -- can take new inspections / leads right now
  failed_logins int not null default 0,
  locked_until timestamptz,
  last_login_at timestamptz,
  onboarding jsonb not null default '{}',                -- {"status": "completed"|"skipped"|"in_progress", "step": n, "at": ...}
  notification_prefs jsonb not null default '{}',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (email),                                        -- one login per address: sign-in needs no "which agency?" step
  unique (tenant_id, id)
);
create index if not exists agency_users_tenant_idx on agency_users (tenant_id, role);

create table user_sessions (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  user_id uuid not null,
  token_hash text not null unique check (length(token_hash) = 64),   -- sha256 of the bearer token; the token itself is never stored
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  last_seen_at timestamptz,
  revoked_at timestamptz,
  user_agent text,
  foreign key (tenant_id, user_id) references agency_users (tenant_id, id) on delete cascade
);
create index if not exists user_sessions_user_idx on user_sessions (user_id, revoked_at);

create table auth_tokens (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  user_id uuid not null,
  purpose text not null check (purpose in ('invite','reset')),
  token_hash text not null unique check (length(token_hash) = 64),
  expires_at timestamptz not null,
  used_at timestamptz,
  created_by text,
  created_at timestamptz not null default now(),
  foreign key (tenant_id, user_id) references agency_users (tenant_id, id) on delete cascade
);

-- One-time tokens are consumed atomically: two simultaneous clicks on the same link cannot both succeed.
create or replace function consume_auth_token(p_token_hash text, p_purpose text)
returns setof auth_tokens
language sql as $$
  update auth_tokens set used_at = now()
   where token_hash = p_token_hash and purpose = p_purpose and used_at is null and expires_at > now()
  returning *;
$$;

-- ───────────────────────── listings (inventory) ─────────────────────────
-- Generic on purpose: a property, a car, a course or a clinic package. What the attributes MEAN comes from the tenant's
-- configuration (inventory.attributes), not from this schema. Columns are the ones every vertical filters on.
create table listings (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  ref text not null check (length(ref) between 1 and 80),          -- the agency's own reference; stable identity (never the title)
  title text not null check (length(title) between 1 and 300),
  description text not null default '',
  category text,                                                    -- e.g. sale | rent | shortlet (configurable)
  item_type text,                                                   -- e.g. flat | duplex | land (configurable)
  status text not null default 'available' check (status in ('available','unavailable','reserved','sold','rented','archived')),
  price_minor bigint check (price_minor is null or price_minor >= 0),
  currency text not null default 'NGN',
  price_period text check (price_period is null or price_period in ('total','year','month','week','night')),
  location text,                                                    -- neighbourhood / area
  city text,
  attributes jsonb not null default '{}',                           -- configured attributes: bedrooms, parking, payment_plan, ...
  features text[] not null default '{}',
  media jsonb not null default '[]',                                -- [{"type": "image"|"video"|"document", "url": "..."}]
  url text,
  internal_notes text,                                              -- NEVER sent to customers
  assigned_user_id uuid,
  status_changed_at timestamptz,
  created_by uuid,
  updated_by uuid,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (tenant_id, ref),
  unique (tenant_id, id)
);
create index if not exists listings_search_idx on listings (tenant_id, status, category, price_minor);
create index if not exists listings_location_idx on listings (tenant_id, lower(location));
create index if not exists listings_updated_idx on listings (tenant_id, updated_at desc);

-- ───────────────────────── leads ─────────────────────────
create table leads (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  contact_id uuid not null,
  conversation_id uuid,
  stage text not null default 'new' check (stage in ('new','qualified','matched','engaged','booking_requested','booking_scheduled','negotiation','won','lost')),
  stage_source text not null default 'auto' check (stage_source in ('auto','manual')),
  priority text not null default 'normal' check (priority in ('low','normal','high','urgent')),
  score int not null default 0 check (score between 0 and 100),
  assigned_user_id uuid,
  requirements jsonb not null default '{}',
  summary text not null default '',
  source text not null default 'whatsapp',
  lost_reason text,
  last_activity_at timestamptz,
  next_follow_up_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (tenant_id, contact_id),
  unique (tenant_id, id),
  foreign key (tenant_id, contact_id) references contacts (tenant_id, id) on delete cascade
);
create index if not exists leads_board_idx on leads (tenant_id, stage, last_activity_at desc);
create index if not exists leads_assignee_idx on leads (tenant_id, assigned_user_id);

create table lead_events (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  lead_id uuid not null,
  kind text not null,                                   -- created | stage | assigned | note | follow_up | priority | booking | listing_shown
  actor_type text not null default 'system' check (actor_type in ('system','assistant','user','platform')),
  actor_id text,
  data jsonb not null default '{}',
  created_at timestamptz not null default now(),
  foreign key (tenant_id, lead_id) references leads (tenant_id, id) on delete cascade
);
create index if not exists lead_events_lead_idx on lead_events (tenant_id, lead_id, created_at);

-- ───────────────────────── inspections (bookings, extended) ─────────────────────────
alter table bookings add column if not exists listing_id uuid;
alter table bookings add column if not exists lead_id uuid;
alter table bookings add column if not exists assigned_user_id uuid;
alter table bookings add column if not exists scheduled_at timestamptz;
alter table bookings add column if not exists duration_minutes int not null default 60 check (duration_minutes between 5 and 480);
alter table bookings add column if not exists completed_at timestamptz;
alter table bookings add column if not exists cancel_reason text;
alter table bookings drop constraint if exists bookings_status_check;
alter table bookings add constraint bookings_status_check check (status in ('pending','confirmed','declined','cancelled','completed','no_show'));
create index if not exists bookings_schedule_idx on bookings (tenant_id, scheduled_at) where status = 'confirmed';

-- Confirm or reschedule an inspection WITHOUT double-booking the agent or the property. The advisory lock serialises
-- concurrent schedulers for the same tenant, so two staff confirming overlapping slots at the same moment cannot both win.
create or replace function schedule_booking_tx(p_tenant_id uuid, p_booking_id uuid, p_scheduled_at timestamptz, p_duration int,
                                               p_assigned_user_id uuid, p_notes text, p_allowed_from text[])
returns setof bookings
language plpgsql as $$
declare b bookings; clash uuid; p_end timestamptz;
begin
  perform pg_advisory_xact_lock(hashtext('schedule:' || p_tenant_id::text));
  p_end := p_scheduled_at + make_interval(mins => p_duration);
  select * into b from bookings where id = p_booking_id and tenant_id = p_tenant_id for update;
  if not found or not (b.status = any(p_allowed_from)) then
    return;
  end if;
  select x.id into clash from bookings x
   where x.tenant_id = p_tenant_id and x.id <> p_booking_id and x.status = 'confirmed' and x.scheduled_at is not null
     and x.scheduled_at < p_end and x.scheduled_at + make_interval(mins => x.duration_minutes) > p_scheduled_at
     and ((p_assigned_user_id is not null and x.assigned_user_id = p_assigned_user_id) or (b.listing_id is not null and x.listing_id = b.listing_id))
   limit 1;
  if clash is not null then
    raise exception 'BOOKING_CONFLICT %', clash using errcode = 'P0409';
  end if;
  update bookings set status = 'confirmed', scheduled_at = p_scheduled_at, confirmed_at = p_scheduled_at, duration_minutes = p_duration,
                      assigned_user_id = p_assigned_user_id, staff_notes = coalesce(p_notes, staff_notes), updated_at = now()
   where id = p_booking_id returning * into b;
  insert into messages (tenant_id, conversation_id, direction, sender_type, content, content_type, meta)
  values (p_tenant_id, b.conversation_id, 'outbound', 'system', 'Inspection scheduled: ' || b.subject, 'system', jsonb_build_object('booking_id', b.id));
  return next b;
end $$;

-- ───────────────────────── agency settings ─────────────────────────
-- Operating HOURS stay in the business configuration (one source of truth, used by the assistant). These are the
-- operational settings the configuration never had.
create table agency_settings (
  tenant_id uuid primary key references tenants(id) on delete cascade,
  inspection_hours jsonb not null default '{}',          -- same shape as config hours: {"default": ["09:00","17:00"], "6": null}
  slot_minutes int not null default 60 check (slot_minutes between 15 and 240),
  holidays jsonb not null default '[]',                  -- [{"date": "2026-12-25", "label": "Christmas"}]
  closure jsonb,                                         -- {"from": "...", "to": "...", "message": "..."} temporary closure
  escalation jsonb not null default '{}',                -- {"name": "...", "phone": "...", "email": "..."}
  auto_assign boolean not null default false,
  updated_at timestamptz not null default now()
);

-- ───────────────────────── audit + notifications ─────────────────────────
create table audit_log (
  id bigint generated always as identity primary key,
  tenant_id uuid not null references tenants(id) on delete cascade,
  actor_type text not null check (actor_type in ('user','platform','system')),
  actor_id text,
  action text not null,
  entity_type text,
  entity_id text,
  data jsonb not null default '{}',
  created_at timestamptz not null default now()
);
create index if not exists audit_log_tenant_idx on audit_log (tenant_id, created_at desc);

create table notifications (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  user_id uuid,                                          -- NULL = everyone in the agency
  kind text not null,
  title text not null,
  body text not null default '',
  link text,
  read_by jsonb not null default '[]',                   -- user ids that have read a broadcast notification
  created_at timestamptz not null default now()
);
create index if not exists notifications_tenant_idx on notifications (tenant_id, created_at desc);

-- P0-11 (HZ-030) is NOT here: `create index concurrently` cannot run inside a transaction. Run it separately if wanted:
--   create index concurrently if not exists messages_tenant_time_idx on messages (tenant_id, created_at);

-- ───────────────────────── RLS + privileges (same policy as 0001) ─────────────────────────
alter table agency_users enable row level security;
alter table user_sessions enable row level security;
alter table auth_tokens enable row level security;
alter table listings enable row level security;
alter table leads enable row level security;
alter table lead_events enable row level security;
alter table agency_settings enable row level security;
alter table audit_log enable row level security;
alter table notifications enable row level security;
revoke all on agency_users, user_sessions, auth_tokens, listings, leads, lead_events, agency_settings, audit_log, notifications from anon, authenticated;
revoke all on function consume_auth_token(text, text) from anon, authenticated, public;
revoke all on function schedule_booking_tx(uuid, uuid, timestamptz, int, uuid, text, text[]) from anon, authenticated, public;

drop trigger if exists agency_users_updated on agency_users;
create trigger agency_users_updated before update on agency_users for each row execute function set_updated_at();
drop trigger if exists listings_updated on listings;
create trigger listings_updated before update on listings for each row execute function set_updated_at();
drop trigger if exists leads_updated on leads;
create trigger leads_updated before update on leads for each row execute function set_updated_at();

commit;
