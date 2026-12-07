-- ROLLBACK for 0011_agency_portal.sql. Drops ONLY what 0011 created. Run only after taking a backup, and only if the
-- portal must be removed: it DELETES all agency users, listings, leads, lead history, notifications and the audit log.
-- Bookings keep every row; only the columns 0011 added are dropped, and rows with a status 0011 introduced
-- ('completed', 'no_show') are mapped back to the closest original status first so the old constraint can be restored.
begin;
drop function if exists schedule_booking_tx(uuid, uuid, timestamptz, int, uuid, text, text[]);
drop function if exists consume_auth_token(text, text);
drop table if exists notifications;
drop table if exists audit_log;
drop table if exists agency_settings;
drop table if exists lead_events;
drop table if exists leads;
drop table if exists listings;
drop table if exists auth_tokens;
drop table if exists user_sessions;
drop table if exists agency_users;
update bookings set status = 'confirmed' where status = 'completed';
update bookings set status = 'cancelled' where status = 'no_show';
alter table bookings drop constraint if exists bookings_status_check;
alter table bookings add constraint bookings_status_check check (status in ('pending','confirmed','declined','cancelled'));
drop index if exists bookings_schedule_idx;
alter table bookings drop column if exists listing_id, drop column if exists lead_id, drop column if exists assigned_user_id,
  drop column if exists scheduled_at, drop column if exists duration_minutes, drop column if exists completed_at, drop column if exists cancel_reason;
commit;
