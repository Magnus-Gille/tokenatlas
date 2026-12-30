# TokenAtlas cloud ingest: portable core and Cloudflare Worker (slices 1 and 2)

Implements slices 1 and 2 of `docs/architecture/cloud-ingest.md` (TOKEN-207, TOKEN-208): validation, dedupe key, cursor, token
format and the request handler (`POST /v1/ingest`, `GET /v1/events`, `GET /v1/health`) behind two ports (`Db`, `Clock`) in
`src/ports.ts`. No dependencies; Node >= 22.18 runs the TypeScript directly. The Cloudflare parts are thin: `worker/index.ts`
(Request to core, body capped while read), `src/d1-adapter.ts`, `wrangler.toml` and `migrations/sqlite/`. `admin/tokens.ts` is the
operator CLI (SQL on stdout, a minted token once on stderr, strict value patterns).

```
cd cloud-ingest
npm test                                              # unit tests + the contract suite against the reference implementation
node contract/run.ts --local                          # same suite, standalone
TOKENATLAS_CONTRACT_INGEST_TOKEN=... TOKENATLAS_CONTRACT_READ_TOKEN=... node contract/run.ts --url https://ingest.example
```

Tokens are accepted only from the environment (fill them from your secret store; command-line arguments are visible to every
local process and end up in shell history). The runner refuses a non-HTTPS target except on loopback.

The contract suite (`contract/suite.ts`) is black-box HTTP and uses a fresh session id per run, so it can be pointed at any
deployment (Cloudflare now, AWS later) with a staging tenant's tokens. Fixtures in `fixtures/` are produced by the
production hook's own `digest_row()` (`python fixtures/generate.py`); CI fails if they drift.

## Deploy (manual, nothing here is applied by CI)

```
wrangler d1 create tokenatlas-ingest [--jurisdiction eu]    # jurisdiction cannot be changed later: decide first (design section 9)
# put the database_id in wrangler.toml
wrangler d1 migrations apply tokenatlas-ingest --remote
node admin/tokens.ts create-tenant --id <id> --name <name> > t.sql
node admin/tokens.ts mint --tenant <id> --scope ingest --source <env-label> --label "<text>" > i.sql   # token on stderr, once
node admin/tokens.ts mint --tenant <id> --scope read --source mac --label "<text>" > r.sql
wrangler d1 execute tokenatlas-ingest --remote --file t.sql   # then i.sql, r.sql
wrangler deploy
# staging tenant; tokens come from the secret store via the environment, never as arguments:
TOKENATLAS_CONTRACT_INGEST_TOKEN=... TOKENATLAS_CONTRACT_READ_TOKEN=... node contract/run.ts --url https://<worker>
```

No route or custom domain is configured and `workers_dev = false`, so a first deploy is unreachable until the owner decides how to expose it (design section 11 asks for a custom domain from day one; that is a DNS decision). For a throwaway staging deploy set `workers_dev = true`.
The same suite passes against the real runtime locally: `wrangler d1 migrations apply tokenatlas-ingest --local`, seed with the
admin CLI and `wrangler d1 execute ... --local --file`, `wrangler dev --local`, then `node contract/run.ts --url http://localhost:8787` (tokens in the environment).
Rate limiting in front of the Worker (design section 4) is a Cloudflare dashboard rule and is not part of this directory.

Single tenant: `events.seq` is one database-wide sequence that pull envelopes expose, so `create-tenant` refuses to provision a
second tenant (the generated file fails with an error) until tenant-local sequencing exists. `revoke` likewise fails the executed
file when no token was revoked (unknown or already-revoked id), because `wrangler d1 execute --file` discards SELECT results.

## Upgrading

- Order: run `wrangler d1 migrations apply tokenatlas-ingest --remote` BEFORE `wrangler deploy`. The new Worker reads `write_id`,
  `deletion_rev`, `deletion_log` and `job_state`, so on an un-migrated database pulls and ingests that insert new rows answer 500 (health, authentication and duplicate-only ingests still work).
- `0002_review_fixes.sql` starts with a preflight: a database with more than one tenant fails with
  `CHECK constraint failed: single_tenant_required_see_cloud_ingest_README` and nothing is applied. Remove or merge the extra tenants
  (the service is single-tenant until tenant-local sequencing exists) and apply again.
- The migration backfills `deletion_rev = 1` and a `deletion_log` row for tenants with earlier deletions, so cursors issued before
  the upgrade cannot slip past them.
- Admin files rely on `wrangler d1 execute --file` stopping at the first failing statement. Atomicity of the file as a whole is
  not assumed, so `erase` is a single `INSERT` into `erase_ops` whose trigger (migrations `0003_atomic_erase.sql`, `0004_erase_followups.sql`) does the tombstoning, delete, marker/revision bump and log inside that one statement. Each file carries an operation id and a receipt (`erase_ops`), so replaying
  the same file does nothing (a new file, with a new id, is a new operation). A `revoke` or `create-tenant` refusal happens after its
  guard statement only. A refused preflight may leave its small guard table behind; the migration drops it first, so it can be re-applied after fixing the tenant count.
- The refusal guards use `abs(-9223372036854775808)` ("integer overflow") to fail a file. That is verified only on node:sqlite
  (SQLite 3.54.1). It needs one manual check on staging D1: run `revoke --token-id nosuchtoken1` through
  `wrangler d1 execute --remote --file` and confirm the command reports an error.
- Staging checklist before production: (a) on a staging database with two tenants, confirm `migrations apply` refuses with
  `CHECK constraint failed: single_tenant_required_see_cloud_ingest_README`, remove one tenant and re-apply successfully; (b) run
  one retention pass on `wrangler dev --local` (trigger the scheduled handler) against expired rows and check the log line shows
  `events_deleted` greater than 0; (c) the `revoke` check above.

Deviations from the design text, in `migrations/sqlite/0001_init.sql` and `0002_review_fixes.sql` (ingest write id, deletion revision, erase operation id, retention cursor): `tokens.source` (the namespace bound into dedupe
keys) and `tokens.daily_row_cap`, `events.content_hash` (for `duplicate` vs `conflict`).

Behaviour worth knowing:
- Inserts are one statement per ~64 KB chunk (`json_each`), with the daily cap enforced in the statement and the counter
  charged in the same atomic batch. Not verified against real D1 limits yet (slice 2).
- Pull reads in 64-row slices and stops at 1 MB, so a page never loads much more than the cap.
- Unknown keys are stripped before the 16 KB row cap applies; only a raw line over 64 KB is `row_too_large`.

Open items for later slices: the hook (slice 3) must send `session`, keep iteration `type`/`model`, and truncate rather than
send `cwd` over 256 characters, more than 64 iterations or a model such as `<synthetic>` (the validator rejects those and
the client quarantines them); the host adapter (slice 2) must cap the body while reading it and pass a `log` sink; the
Postgres port needs a lock for tombstone-vs-insert and the `json_each` dialect change.

## Retention and erasure (TOKEN-211)

- `src/retention.ts` + the Worker's `scheduled` handler (`[triggers] crons` in `wrangler.toml`, 03:17 UTC daily) delete events whose
  `received_at` is older than the tenant's `retention_days`. Each batch of up to 500 rows is one transaction: tombstones, the
  `deleted_through_seq` marker, the deletion revision and log (below) and the delete. A run is capped at 36 database calls so it
  fits a Worker invocation; the budget is charged as calls happen. Tenants are visited as a circle from a persisted cursor
  (`job_state`): a run goes through the tenants after the cursor, then wraps round to those up to it. A tenant that used up the
  budget after deleting something saves itself as the cursor, so the next run serves the other tenants first and returns to it on
  wraparound; a tenant that was reached but had no budget left goes first next run. Tombstone cleanup drains up to 30,000 expired
  rows per run.
- Cursors carry the tenant's deletion revision (`deletion_rev`, advanced by every committed deletion). `deletion_log` records, per
  revision, the highest seq deleted. A cursor gets 410 only when a deletion after its revision removed a row beyond its position
  (seq greater than the cursor's); deleting rows it already read does not force a re-pull. A cursor from before revisions existed
  (no revision) gets 410 whenever it is below the deletion marker. A page is re-read if a deletion lands while it is being read
  (503 after 3 tries), and a re-pull from zero is never wedged. Tombstones expire after 30 days, quota counters after 14. Only counts are logged.
- `node admin/erase.ts --tenant <id> (--session <id> | --token-id <id> | --before YYYY-MM-DD)` prints SQL for
  `wrangler d1 execute`; the last statement selects the stored erased-row count (`wrangler d1 execute --file` discards SELECT results, so read it afterwards with `SELECT rows_erased FROM erase_ops WHERE op_id = '<id in the file>'`). The tombstone time is the database clock at execution, so a stale file does not shorten the replay window. Export is `GET /v1/events`.
- **Erase is atomic (migrations `0003_atomic_erase.sql` and `0004_erase_followups.sql`; apply both before using the new file, which refuses to run without them).** The file is one `INSERT` into `erase_ops`; its
  trigger tombstones, counts and deletes the rows, raises `deleted_through_seq`/`deletion_rev` and writes the log in the same
  statement, which SQLite and D1 commit or roll back as a unit. A pull, ingest or retention run never sees half an erase, and a replay of the
  same file (same operation id) inserts nothing. The file ends with a guard that fails it when the receipt is not complete (migration 0003 missing or its trigger dropped). Not yet run against real D1 (do `wrangler d1 migrations apply --local` and one erase file on staging first). Remaining caveats: the receipt can outlive the tombstone TTL, so a replay long
  afterwards is still a no-op; the erase is one statement over all matching rows, so a very large erase may hit D1's per-query limits (a tenant-wide erase can be sliced with `--before`; a session or token erase cannot be sliced that way, because a date cutoff does not keep its scope and would delete other sessions' events too); and a cursor issued earlier gets 410 as intended, so re-pull afterwards. Retention (cron) and erase can now run at the same time.
- The cron is configuration only: nothing is deployed by CI, and the trigger starts running when the Worker is deployed.
- Privacy notice draft: `docs/privacy-cloud-ingest.md`.
