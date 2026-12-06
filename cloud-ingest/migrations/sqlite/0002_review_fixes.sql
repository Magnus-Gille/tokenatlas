-- PREFLIGHT (runs first, so a refusal applies nothing): the service is single-tenant until tenant-local sequencing exists
-- (events.seq is database-wide and visible in pull envelopes). A database with more than one tenant fails here with
-- "CHECK constraint failed: single_tenant_required_see_cloud_ingest_README"; see cloud-ingest/README.md (Upgrading).
CREATE TABLE preflight_single_tenant (single_tenant_required_see_cloud_ingest_README INTEGER CHECK (single_tenant_required_see_cloud_ingest_README = 1));
INSERT INTO preflight_single_tenant SELECT CASE WHEN COUNT(*) > 1 THEN 0 ELSE 1 END FROM tenants;
DROP TABLE preflight_single_tenant;
-- Review fixes (TOKEN-206/209/212): a unique id per ingest request (receipts and quota charging no longer key on the clock),
-- a deletion revision that advances on every committed deletion (cursor invalidation), the operation id that pins an
-- operator erase to its own tombstones, and a small continuation store for the retention job.
ALTER TABLE events ADD COLUMN write_id TEXT;
ALTER TABLE tombstones ADD COLUMN op_id TEXT;
ALTER TABLE tenant_state ADD COLUMN deletion_rev INTEGER NOT NULL DEFAULT 0;
CREATE TABLE job_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
-- One row per committed deletion: the highest seq it removed, under the revision it produced. A cursor needs a re-pull only
-- when a deletion after its revision removed a row beyond its position; deleting rows it already read is harmless.
CREATE TABLE deletion_log (tenant_id TEXT NOT NULL, rev INTEGER NOT NULL, max_seq INTEGER NOT NULL, PRIMARY KEY (tenant_id, rev));
-- Backfill for deletions made before this migration: they become revision 1, so cursors issued earlier (which carry no
-- revision) cannot slip past them.
UPDATE tenant_state SET deletion_rev = 1 WHERE deleted_through_seq > 0;
INSERT INTO deletion_log (tenant_id, rev, max_seq) SELECT tenant_id, 1, deleted_through_seq FROM tenant_state WHERE deleted_through_seq > 0;
