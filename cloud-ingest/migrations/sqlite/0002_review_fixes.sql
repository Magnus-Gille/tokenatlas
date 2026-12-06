-- PREFLIGHT (runs first, so a refusal applies nothing): the service is single-tenant until tenant-local sequencing exists
-- (events.seq is database-wide and visible in pull envelopes). A database with more than one tenant fails here with
-- "CHECK constraint failed: single_tenant_required_see_cloud_ingest_README"; see cloud-ingest/README.md (Upgrading).
DROP TABLE IF EXISTS preflight_single_tenant; -- a refused earlier attempt leaves this table behind, so drop it first and the retry works
CREATE TABLE preflight_single_tenant (single_tenant_required_see_cloud_ingest_README INTEGER CONSTRAINT single_tenant_required_see_cloud_ingest_README CHECK (single_tenant_required_see_cloud_ingest_README = 1));
INSERT INTO preflight_single_tenant SELECT CASE WHEN COUNT(*) > 1 THEN 0 ELSE 1 END FROM tenants;
DROP TABLE preflight_single_tenant;
-- Review fixes (TOKEN-206/209/212): a unique id per ingest request (receipts and quota charging no longer key on the clock),
-- a deletion revision that advances on every committed deletion (cursor invalidation), the operation id that pins an
-- operator erase to its own tombstones, and a small continuation store for the retention job.
ALTER TABLE events ADD COLUMN write_id TEXT;
ALTER TABLE tombstones ADD COLUMN op_id TEXT;
ALTER TABLE tenant_state ADD COLUMN deletion_rev INTEGER NOT NULL DEFAULT 0;
CREATE TABLE job_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Operator erase receipt: one row per erase operation id. Replaying the same file finds its receipt and does nothing, and the
-- stored count is what the file's last statement reports.
CREATE TABLE erase_ops (op_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, max_seq INTEGER NOT NULL, rows_erased INTEGER NOT NULL, completed INTEGER NOT NULL DEFAULT 0);
-- Staging for one retention batch: the seqs that are really deleted, so the revision and log are written only for rows that went.
CREATE TABLE purge_stage (batch_id TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (batch_id, seq));
-- One row per committed deletion: the highest seq it removed, under the revision it produced. A cursor needs a re-pull only
-- when a deletion after its revision removed a row beyond its position; deleting rows it already read is harmless.
CREATE TABLE deletion_log (tenant_id TEXT NOT NULL, rev INTEGER NOT NULL, max_seq INTEGER NOT NULL, PRIMARY KEY (tenant_id, rev));
-- Backfill for deletions made before this migration: they become revision 1, so cursors issued earlier (which carry no
-- revision) cannot slip past them.
UPDATE tenant_state SET deletion_rev = 1 WHERE deleted_through_seq > 0;
INSERT INTO deletion_log (tenant_id, rev, max_seq) SELECT tenant_id, 1, deleted_through_seq FROM tenant_state WHERE deleted_through_seq > 0;
