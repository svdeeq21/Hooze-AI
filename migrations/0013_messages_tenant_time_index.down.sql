-- ROLLBACK for 0013: removes the index only (no data). Run ON ITS OWN, like 0013.
drop index concurrently if exists messages_tenant_time_idx;
