// Operator erasure (design section 9): prints SQL for `wrangler d1 execute`, like admin/tokens.ts. Erase by session, by token or by
// date, always inside one tenant. The erase is one atomic statement: rows are tombstoned (so a queued retry or a transcript reread cannot bring them back),
// `deleted_through_seq` is raised (cursors behind it answer 410 and re-pull) and the rows are deleted together. Export is the pull API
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
  if (values.session !== undefined) {
    if (!ID.test(values.session)) throw new Error("--session has characters outside the session id grammar");
  } else if (values["token-id"] !== undefined) {
    if (!/^[a-z0-9]{8,32}$/.test(values["token-id"])) throw new Error("--token-id must be 8-32 lower-case letters or digits");
  } else {
    const d = values.before as string;
    if (!/^\d{4}-\d\d-\d\d$/.test(d) || !isRealDate(d)) throw new Error("--before must be a date like 2026-10-01");
  }
  const t = q(tenant);
  // The whole erase is ONE statement: an INSERT into erase_ops whose AFTER INSERT trigger (migrations/sqlite/0003_atomic_erase.sql, recreated by 0004_erase_followups.sql)
  // tombstones the rows, deletes them, raises the deletion marker and revision and logs it. A single statement commits or rolls
  // back as a unit on SQLite and D1, so no reader, retention run or ingest can see half an erase. A replay of the same file hits
  // ON CONFLICT DO NOTHING, inserts nothing and fires nothing. The tombstone time is the database clock at execution.
  const target = values.session ?? values["token-id"] ?? `${values.before}T00:00:00.000Z`;
  const kind = values.session !== undefined ? "session" : values["token-id"] !== undefined ? "token" : "before";
  const sql = [
    // The receipt is only written while the erase trigger and the 0004 index exist: with migration 0003/0004 missing or the trigger dropped nothing is inserted, so no
    // half-made receipt blocks a replay of this same file once the trigger is back.
    `INSERT INTO erase_ops (op_id, tenant_id, max_seq, rows_erased, kind, target) SELECT ${q(opId)}, ${t}, 0, 0, ${q(kind)}, ${q(target)} WHERE EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'erase_ops_apply') AND EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'tombstones_op') ON CONFLICT (op_id) DO NOTHING;`,
    // Fails the file unless the operation has a completed receipt, so a missing trigger or migration is an error and not an "erased 0 rows".
    `SELECT abs(-9223372036854775808) WHERE NOT EXISTS (SELECT 1 FROM erase_ops WHERE op_id = ${q(opId)} AND completed = 1);`,
    `SELECT rows_erased AS erased_rows FROM erase_ops WHERE op_id = ${q(opId)};`,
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
