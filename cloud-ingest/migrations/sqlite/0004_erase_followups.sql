-- Follow-ups from the Codex review of #281 (TOKEN-222). Recreates the erase trigger from 0003 with three changes:
--  * the erased identifier (session id, token id or cutoff) is no longer kept on the receipt: `target` is cleared when the erase completes
--    (and for receipts already completed, below), so the live database does not hold an erased identifier after the tombstones expire;
--  * the row count and highest seq come from one scan instead of two;
--  * the tombstone lookup by (tenant, op) is indexed, so an erase no longer scans the tenant's whole tombstone history.
CREATE INDEX IF NOT EXISTS tombstones_op ON tombstones (tenant_id, op_id, dedupe_key) WHERE op_id IS NOT NULL;
UPDATE erase_ops SET target = NULL WHERE completed = 1;
DELETE FROM erase_ops WHERE completed = 0 AND kind IS NOT NULL; -- a file that ran while the trigger was missing left a receipt that did nothing and would block its replay
DROP TRIGGER IF EXISTS erase_ops_apply;
CREATE TRIGGER erase_ops_apply AFTER INSERT ON erase_ops WHEN NEW.kind IS NOT NULL BEGIN
  INSERT INTO tombstones (tenant_id, dedupe_key, deleted_at, op_id)
    SELECT tenant_id, dedupe_key, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), NEW.op_id FROM events
    WHERE NEW.kind = 'session' AND tenant_id = NEW.tenant_id AND session_id = NEW.target
    ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET deleted_at = excluded.deleted_at, op_id = excluded.op_id;
  INSERT INTO tombstones (tenant_id, dedupe_key, deleted_at, op_id)
    SELECT tenant_id, dedupe_key, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), NEW.op_id FROM events
    WHERE NEW.kind = 'token' AND tenant_id = NEW.tenant_id AND token_id = NEW.target
    ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET deleted_at = excluded.deleted_at, op_id = excluded.op_id;
  INSERT INTO tombstones (tenant_id, dedupe_key, deleted_at, op_id)
    SELECT tenant_id, dedupe_key, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), NEW.op_id FROM events
    WHERE NEW.kind = 'before' AND tenant_id = NEW.tenant_id AND received_at < NEW.target
    ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET deleted_at = excluded.deleted_at, op_id = excluded.op_id;
  UPDATE erase_ops SET (max_seq, rows_erased) = (
    SELECT COALESCE(MAX(e.seq), 0), COUNT(*) FROM events e
    WHERE e.tenant_id = NEW.tenant_id AND e.dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = NEW.tenant_id AND op_id = NEW.op_id))
    WHERE op_id = NEW.op_id;
  DELETE FROM events WHERE tenant_id = NEW.tenant_id AND dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = NEW.tenant_id AND op_id = NEW.op_id);
  INSERT INTO tenant_state (tenant_id, generation, deleted_through_seq, deletion_rev)
    SELECT tenant_id, 1, max_seq, 1 FROM erase_ops WHERE op_id = NEW.op_id AND rows_erased > 0
    ON CONFLICT (tenant_id) DO UPDATE SET deleted_through_seq = MAX(deleted_through_seq, excluded.deleted_through_seq), deletion_rev = deletion_rev + 1;
  INSERT INTO deletion_log (tenant_id, rev, max_seq)
    SELECT tenant_id, (SELECT deletion_rev FROM tenant_state WHERE tenant_id = NEW.tenant_id), max_seq FROM erase_ops WHERE op_id = NEW.op_id AND rows_erased > 0
    ON CONFLICT (tenant_id, rev) DO UPDATE SET max_seq = MAX(max_seq, excluded.max_seq);
  UPDATE erase_ops SET completed = 1, target = NULL WHERE op_id = NEW.op_id;
END;
