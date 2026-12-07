-- ROLLBACK for 0014_website_listings_feed.sql. Take a backup first. Read before running:
--   * Every website key stops working at once (the keys table is dropped). The agency's developer would need a new key after 0014 is
--     applied again.
--   * The delivery history is deleted.
--   * listings.source, listings.source_updated_at and listings.source_status are dropped: NO LISTING IS DELETED, but Hooze forgets which
--     listings came from the website (re-applying 0014 marks them all 'portal' until the website sends them again).
-- Deploy code from before 0014 first, or the website feed answers "migration 0014 not applied".
begin;

drop table if exists listing_feed_log;
drop table if exists listing_feed_keys;

drop index if exists listings_source_idx;
alter table listings drop constraint if exists listings_source_check;
alter table listings drop column if exists source, drop column if exists source_updated_at, drop column if exists source_status;

commit;
