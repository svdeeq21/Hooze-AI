-- 0013 (audit HZ-030): an index for "this client's messages since <time>" (dashboard stats, weekly reports). OPTIONAL and non-destructive.
--
-- `create index concurrently` builds the index WITHOUT blocking customers' messages, but Postgres refuses to run it inside a
-- transaction. So run this file ON ITS OWN: in the Supabase SQL editor, paste only the statement below and run it (not together
-- with another migration). It can take a few minutes on a large messages table; nothing else has to stop.
-- If it is interrupted, Postgres may leave an INVALID index behind: run 0013_messages_tenant_time_index.down.sql, then this again.
create index concurrently if not exists messages_tenant_time_idx on messages (tenant_id, created_at);
