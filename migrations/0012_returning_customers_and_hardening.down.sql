-- ROLLBACK for 0012_returning_customers_and_hardening.sql. Take a backup first. Read before running:
--   * It REFUSES to run (and changes nothing) if any customer now has more than one lead: the old "one lead per customer, ever" rule
--     cannot be restored without deleting leads. Keep 0012 in that case, or merge those leads by hand first.
--   * It DELETES the list of team documents (listing_documents). The files stay in the private storage bucket until removed there.
--   * It DROPS the receipt columns (receipt_sent_at, receipt_attempts) and the API key columns (expires_at, last_used_at): keys that
--     had an expiry no longer expire. No order, key, lead or message row is deleted.
--   * Stats count test chats again (the 0004 functions are restored).
-- Deploy code from before 0012 first, or the features that use these columns answer "migration 0012 not applied".
begin;

do $$
begin
  if exists (select 1 from leads group by tenant_id, contact_id having count(*) > 1) then
    raise exception 'Not rolled back: some customers have more than one lead (a returning customer). Keep 0012, or merge those leads by hand first.';
  end if;
end $$;
drop index if exists leads_one_open_per_contact;
drop index if exists leads_contact_idx;
alter table leads add constraint leads_tenant_id_contact_id_key unique (tenant_id, contact_id);

drop table if exists listing_documents;

drop index if exists orders_receipt_due_idx;
alter table orders drop column if exists receipt_sent_at, drop column if exists receipt_attempts;
alter table api_keys drop column if exists expires_at, drop column if exists last_used_at;

create or replace function tenant_stats(p_tenant_id uuid, p_since24 timestamptz, p_since7d timestamptz)
returns jsonb language sql stable as $$
  select jsonb_build_object(
    'conversations', (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from conversations where tenant_id = p_tenant_id group by status) c),
    'orders',        (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from orders where tenant_id = p_tenant_id group by status) o),
    'bookings',      (select coalesce(jsonb_object_agg(status, n), '{}') from (select status, count(*) n from bookings where tenant_id = p_tenant_id group by status) b),
    'inbound_24h',   (select count(*) from messages where tenant_id = p_tenant_id and direction = 'inbound' and created_at >= p_since24),
    'bot_24h',       (select count(*) from messages where tenant_id = p_tenant_id and direction = 'outbound' and sender_type = 'bot' and created_at >= p_since24),
    'revenue_total', (select coalesce(sum(subtotal_minor), 0) from orders where tenant_id = p_tenant_id and status in ('PAID', 'PREPARING', 'READY', 'COMPLETED')),
    'revenue_7d',    (select coalesce(sum(subtotal_minor), 0) from orders where tenant_id = p_tenant_id and status in ('PAID', 'PREPARING', 'READY', 'COMPLETED') and paid_at >= p_since7d)
  )
$$;

create or replace function platform_conversation_counts()
returns table (tenant_id uuid, total bigint, handoff bigint) language sql stable as $$
  select tenant_id, count(*), count(*) filter (where status = 'handoff') from conversations group by tenant_id
$$;

revoke all on function tenant_stats(uuid, timestamptz, timestamptz) from anon, authenticated, public;
revoke all on function platform_conversation_counts() from anon, authenticated, public;

commit;
