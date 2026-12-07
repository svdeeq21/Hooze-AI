-- 0012: returning customers, private team documents, API key expiry, receipt retries, test chats left out of the numbers.
--
-- NO ROW IS DELETED and no existing column is dropped or renamed. What changes:
--   * leads: the rule "one lead per customer, EVER" becomes "one OPEN lead per customer" (a partial unique index). A customer who
--     comes back after a won or lost lead can then get a new lead (audit HZ-013). Every row the old rule accepted, the new one accepts.
--   * orders: two new columns, receipt_sent_at and receipt_attempts (audit HZ-024). Orders ALREADY paid are marked as receipted
--     (receipt_sent_at = paid_at) so the new retry job never re-sends an old receipt. Only the new column is written: the orders
--     updated_at trigger is switched off for that one statement so no existing timestamp changes.
--   * api_keys: two new nullable columns, expires_at and last_used_at (audit HZ-021).
--   * listing_documents: a new table for the team's private documents (audit HZ-023). The files themselves live in the PRIVATE
--     storage bucket "<media bucket>-private", which the app creates on first upload.
--   * tenant_stats / platform_conversation_counts: same output shape; conversations, messages, orders and bookings from the web test
--     chat and demo links are no longer counted (audit HZ-029).
--
-- BEFORE RUNNING (production):
--   1. Take a backup and confirm it restores (Supabase dashboard -> Database -> Backups, or `pg_dump --format=custom`).
--   2. Run this file in ONE transaction (the SQL editor does). The code tolerates it being absent: team documents answer
--      "migration 0012 not applied", receipts are sent once as before, a returning customer's won/lost lead is reopened instead of
--      a new one being created, and keys work without expiry. So deploy order does not matter, but run it soon after deploying.
--   3. Optional, separately and ON ITS OWN: 0013_messages_tenant_time_index.sql (it cannot run inside a transaction).
--   4. Rollback: 0012_returning_customers_and_hardening.down.sql (read its header first).

begin;

-- ───────────────────────── leads: one OPEN lead per customer ─────────────────────────
-- Drop the 0011 constraint unique (tenant_id, contact_id) by its columns, whatever name Postgres gave it.
do $$
declare c text;
begin
  select con.conname into c
    from pg_constraint con
   where con.conrelid = 'leads'::regclass and con.contype = 'u'
     and (select array_agg(att.attname::text order by att.attname)
            from unnest(con.conkey) k join pg_attribute att on att.attrelid = con.conrelid and att.attnum = k) = array['contact_id', 'tenant_id'];
  if c is not null then
    execute format('alter table leads drop constraint %I', c);
  end if;
end $$;
create unique index if not exists leads_one_open_per_contact on leads (tenant_id, contact_id) where stage not in ('won', 'lost');
create index if not exists leads_contact_idx on leads (tenant_id, contact_id, created_at desc);   -- "this customer's leads, newest first"

-- ───────────────────────── orders: receipt delivery ─────────────────────────
alter table orders add column if not exists receipt_sent_at timestamptz;
alter table orders add column if not exists receipt_attempts int not null default 0 check (receipt_attempts >= 0);
alter table orders disable trigger t_orders_upd;
update orders set receipt_sent_at = coalesce(paid_at, updated_at)
 where receipt_sent_at is null and status in ('PAID', 'PREPARING', 'READY', 'COMPLETED');
alter table orders enable trigger t_orders_upd;
create index if not exists orders_receipt_due_idx on orders (tenant_id, paid_at) where receipt_sent_at is null and paid_at is not null;

-- ───────────────────────── api keys: expiry and last use ─────────────────────────
alter table api_keys add column if not exists expires_at timestamptz;
alter table api_keys add column if not exists last_used_at timestamptz;

-- ───────────────────────── private team documents ─────────────────────────
create table listing_documents (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references tenants(id) on delete cascade,
  listing_id uuid not null,
  name text not null check (length(name) between 1 and 200),
  path text not null check (length(path) between 1 and 500),      -- object path in the PRIVATE bucket; never sent to a browser
  content_type text not null,
  bytes bigint not null default 0 check (bytes >= 0),
  uploaded_by uuid,
  created_at timestamptz not null default now(),
  unique (tenant_id, id),
  foreign key (tenant_id, listing_id) references listings (tenant_id, id) on delete cascade
);
create index if not exists listing_documents_listing_idx on listing_documents (tenant_id, listing_id, created_at desc);

-- ───────────────────────── stats without test chats ─────────────────────────
create or replace function tenant_stats(p_tenant_id uuid, p_since24 timestamptz, p_since7d timestamptz)
returns jsonb language sql stable as $$
  with web as (select id from channels where tenant_id = p_tenant_id and kind = 'web_demo'),
       testers as (select distinct contact_id from conversations where tenant_id = p_tenant_id and channel_id in (select id from web))
  select jsonb_build_object(
    'conversations', (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from conversations
                        where tenant_id = p_tenant_id and channel_id not in (select id from web) group by status) c),
    'orders',        (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from orders
                        where tenant_id = p_tenant_id and contact_id not in (select contact_id from testers) group by status) o),
    'bookings',      (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from bookings
                        where tenant_id = p_tenant_id and contact_id not in (select contact_id from testers) group by status) b),
    'inbound_24h',   (select count(*) from messages where tenant_id = p_tenant_id and direction = 'inbound' and created_at >= p_since24
                        and (channel_id is null or channel_id not in (select id from web))),
    'bot_24h',       (select count(*) from messages where tenant_id = p_tenant_id and direction = 'outbound' and sender_type = 'bot' and created_at >= p_since24
                        and (channel_id is null or channel_id not in (select id from web))),
    'revenue_total', (select coalesce(sum(subtotal_minor), 0) from orders where tenant_id = p_tenant_id and status in ('PAID', 'PREPARING', 'READY', 'COMPLETED')
                        and contact_id not in (select contact_id from testers)),
    'revenue_7d',    (select coalesce(sum(subtotal_minor), 0) from orders where tenant_id = p_tenant_id and status in ('PAID', 'PREPARING', 'READY', 'COMPLETED')
                        and paid_at >= p_since7d and contact_id not in (select contact_id from testers))
  )
$$;

create or replace function platform_conversation_counts()
returns table (tenant_id uuid, total bigint, handoff bigint) language sql stable as $$
  select c.tenant_id, count(*), count(*) filter (where c.status = 'handoff')
    from conversations c join channels ch on ch.id = c.channel_id
   where ch.kind <> 'web_demo'
   group by c.tenant_id
$$;

-- ───────────────────────── RLS + privileges (same policy as 0001) ─────────────────────────
alter table listing_documents enable row level security;
revoke all on listing_documents from anon, authenticated;
revoke all on function tenant_stats(uuid, timestamptz, timestamptz) from anon, authenticated, public;
revoke all on function platform_conversation_counts() from anon, authenticated, public;

commit;
