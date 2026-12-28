-- Atomic operator erase (TOKEN-222). Until now `admin/erase.ts` printed several statements and relied on their order, because
-- `wrangler d1 execute --file` gives no transaction across statements. Now the whole erase is ONE INSERT into erase_ops: this
-- trigger tombstones, counts, deletes, raises the deletion marker/revision and logs it, all inside that single statement, so
-- SQLite/D1 commits or rolls back the lot. A replayed file hits ON CONFLICT DO NOTHING, inserts nothing and fires nothing.
ALTER TABLE erase_ops ADD COLUMN kind TEXT;    -- 'session' | 'token' | 'before'; NULL for receipts written by the older multi-statement files
ALTER TABLE erase_ops ADD COLUMN target TEXT;  -- the session id, token id or received_at cutoff (ISO) to erase
-- One statement per kind (not a CASE) so each uses its index; an unknown kind is refused instead of leaving a completed empty receipt.
CREATE TRIGGER erase_ops_kind BEFORE INSERT ON erase_ops WHEN NEW.kind IS NOT NULL AND NEW.kind NOT IN ('session', 'token', 'before') BEGIN SELECT RAISE(ABORT, 'unknown erase kind'); END;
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
  UPDATE erase_ops SET
    max_seq = COALESCE((SELECT MAX(seq) FROM events WHERE tenant_id = NEW.tenant_id AND dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = NEW.tenant_id AND op_id = NEW.op_id)), 0),
    rows_erased = (SELECT COUNT(*) FROM events WHERE tenant_id = NEW.tenant_id AND dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = NEW.tenant_id AND op_id = NEW.op_id))
    WHERE op_id = NEW.op_id;
  DELETE FROM events WHERE tenant_id = NEW.tenant_id AND dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = NEW.tenant_id AND op_id = NEW.op_id);
  INSERT INTO tenant_state (tenant_id, generation, deleted_through_seq, deletion_rev)
    SELECT tenant_id, 1, max_seq, 1 FROM erase_ops WHERE op_id = NEW.op_id AND rows_erased > 0
    ON CONFLICT (tenant_id) DO UPDATE SET deleted_through_seq = MAX(deleted_through_seq, excluded.deleted_through_seq), deletion_rev = deletion_rev + 1;
  INSERT INTO deletion_log (tenant_id, rev, max_seq)
    SELECT tenant_id, (SELECT deletion_rev FROM tenant_state WHERE tenant_id = NEW.tenant_id), max_seq FROM erase_ops WHERE op_id = NEW.op_id AND rows_erased > 0
    ON CONFLICT (tenant_id, rev) DO UPDATE SET max_seq = MAX(max_seq, excluded.max_seq);
  UPDATE erase_ops SET completed = 1 WHERE op_id = NEW.op_id;
END;
