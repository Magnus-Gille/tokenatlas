-- Review fixes (TOKEN-206/209/212): a unique id per ingest request (receipts and quota charging no longer key on the clock),
-- a deletion revision that advances on every committed deletion (cursor invalidation), the operation id that pins an
-- operator erase to its own tombstones, and a small continuation store for the retention job.
ALTER TABLE events ADD COLUMN write_id TEXT;
ALTER TABLE tombstones ADD COLUMN op_id TEXT;
ALTER TABLE tenant_state ADD COLUMN deletion_rev INTEGER NOT NULL DEFAULT 0;
CREATE TABLE job_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
