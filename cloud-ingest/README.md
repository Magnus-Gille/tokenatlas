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
  `deleted_through_seq` marker (cursors behind it answer 410 and re-pull) and the delete. At most 20 batches per tenant per run;
  the next day continues (the whole run is capped at 36 database calls so it fits a Worker invocation). Retention visits tenants in
  stable order from a persisted cursor (`job_state`), so a run that ends early resumes where it stopped, and tombstone cleanup drains
  up to 30,000 expired rows per run. Pull cursors carry the tenant's deletion revision (`deletion_rev`, advanced by every committed
  deletion); a cursor that predates a deletion beyond its position gets 410, and a page is re-read if a deletion lands while it is
  being read, so a re-pull from zero is never wedged by one. Tombstones expire after 30 days, quota counters after 14. Only counts are logged.
- `node admin/erase.ts --tenant <id> (--session <id> | --token-id <id> | --before YYYY-MM-DD)` prints SQL for
  `wrangler d1 execute`; the last statement selects the erased row count (note: `wrangler d1 execute --file` discards SELECT results, so verify with a count query). The tombstone time is the database clock at execution, so a stale file does not shorten the replay window. Export is `GET /v1/events`.
- The cron is configuration only: nothing is deployed by CI, and the trigger starts running when the Worker is deployed.
- Privacy notice draft: `docs/privacy-cloud-ingest.md`.
