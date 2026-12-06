// Operator erasure (design section 9): prints SQL for `wrangler d1 execute`, like admin/tokens.ts. Erase by session, by token or by
// date, always inside one tenant. Rows are tombstoned first (so a queued retry or a transcript reread cannot bring them back),
// `deleted_through_seq` is raised (cursors behind it answer 410 and re-pull), then the rows are deleted. Export is the pull API
// itself (GET /v1/events). Erasure is not absolute: D1 Time Travel keeps deleted data restorable for a limited window, and
// local copies and snapshots on the Mac/Pi are untouched (privacy notice, docs/privacy-cloud-ingest.md).
//
//   node admin/erase.ts --tenant <id> --session <session_id>            > erase.sql
//   node admin/erase.ts --tenant <id> --token-id <id>                   > erase.sql
//   node admin/erase.ts --tenant <id> --before 2026-10-01               > erase.sql   (on received_at)
//   wrangler d1 execute <db> --remote --file erase.sql      # wrangler discards the final SELECT: read the count from erase_ops (op_id is in the file)
import { randomUUID } from "node:crypto";
import { parseArgs } from "node:util";
import { isRealDate } from "../src/validate.ts";

const ID = /^[A-Za-z0-9_-]{1,64}$/;
const q = (s: string) => `'${s.replace(/'/g, "''")}'`;

export function run(argv: string[], opId = randomUUID()): { sql: string } {
  const { values } = parseArgs({ args: argv, options: { tenant: { type: "string" }, session: { type: "string" }, "token-id": { type: "string" }, before: { type: "string" } } });
  const tenant = values.tenant;
  if (typeof tenant !== "string" || !ID.test(tenant)) throw new Error("--tenant is required (letters, digits, _ and -)");
  const chosen = [values.session, values["token-id"], values.before].filter((v) => v !== undefined);
  if (chosen.length !== 1) throw new Error("give exactly one of --session, --token-id or --before");
  let where: string;
  if (values.session !== undefined) {
    if (!ID.test(values.session)) throw new Error("--session has characters outside the session id grammar");
    where = `session_id = ${q(values.session)}`;
  } else if (values["token-id"] !== undefined) {
    if (!/^[a-z0-9]{8,32}$/.test(values["token-id"])) throw new Error("--token-id must be 8-32 lower-case letters or digits");
    where = `token_id = ${q(values["token-id"])}`;
  } else {
    const d = values.before as string;
    if (!/^\d{4}-\d\d-\d\d$/.test(d) || !isRealDate(d)) throw new Error("--before must be a date like 2026-10-01");
    where = `received_at < ${q(`${d}T00:00:00.000Z`)}`;
  }
  const t = q(tenant);
  // The replay window starts when the file executes, so the tombstone time is the database clock (never the time the file was
  // generated), and the rows are pinned by this run's operation id instead of by a timestamp.
  const stamp = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')";
  const op = q(opId);
  const scope = `tenant_id = ${t} AND ${where}`;
  // The rows are pinned by identity: statement 1 tombstones them under this operation id (refreshing older tombstones), and
  // the later statements only touch events whose key carries that id, so a row ingested while the file runs, even for the
  // same session or token, is never deleted without a tombstone.
  const mine = `dedupe_key IN (SELECT dedupe_key FROM tombstones WHERE tenant_id = ${t} AND op_id = ${op})`;
  // Order matters if the file is not applied atomically: rows are deleted BEFORE the revision advances, so a reader can never
  // hold a cursor stamped with the new revision while a row it has not read is still to be deleted. A reader in between gets
  // the old revision and is expired by the later bump. The receipt (erase_ops, written once per operation id) makes a replay of
  // the same file a no-op: its tombstone statement is guarded by the receipt, and the bump/log run only while it is incomplete.
  const receipt = `FROM erase_ops WHERE op_id = ${op} AND rows_erased > 0 AND completed = 0`;
  const sql = [
    `INSERT INTO tombstones (tenant_id, dedupe_key, deleted_at, op_id) SELECT tenant_id, dedupe_key, ${stamp}, ${op} FROM events WHERE ${scope} AND NOT EXISTS (SELECT 1 FROM erase_ops WHERE op_id = ${op}) ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET deleted_at = excluded.deleted_at, op_id = excluded.op_id;`,
    `INSERT INTO erase_ops (op_id, tenant_id, max_seq, rows_erased) SELECT ${op}, ${t}, COALESCE(MAX(seq), 0), COUNT(*) FROM events WHERE tenant_id = ${t} AND ${mine} ON CONFLICT (op_id) DO NOTHING;`,
    `DELETE FROM events WHERE tenant_id = ${t} AND ${mine};`,
    `INSERT INTO tenant_state (tenant_id, generation, deleted_through_seq, deletion_rev) SELECT ${t}, 1, max_seq, 1 ${receipt} ON CONFLICT (tenant_id) DO UPDATE SET deleted_through_seq = MAX(deleted_through_seq, excluded.deleted_through_seq), deletion_rev = deletion_rev + 1;`,
    `INSERT INTO deletion_log (tenant_id, rev, max_seq) SELECT ${t}, (SELECT deletion_rev FROM tenant_state WHERE tenant_id = ${t}), max_seq ${receipt} ON CONFLICT (tenant_id, rev) DO UPDATE SET max_seq = MAX(max_seq, excluded.max_seq);`, // conservative merge when another writer logged the same revision
    `UPDATE erase_ops SET completed = 1 WHERE op_id = ${op};`,
    `SELECT rows_erased AS erased_rows FROM erase_ops WHERE op_id = ${op};`,
    "",
  ].join("\n");
  return { sql };
}

if (import.meta.main) {
  try {
    process.stdout.write(run(process.argv.slice(2)).sql);
  } catch (e) {
    process.stderr.write(`${(e as Error).message}\n`);
    process.exit(2);
  }
}
