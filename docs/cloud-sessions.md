# Cloud sessions: usage digest (TOKEN-200, TOKEN-201 proof of concept)

Claude Code sessions that run in Anthropic cloud containers (claude.ai/code, project threads) write the ordinary
transcript to `~/.claude/projects/-home-user/<session-id>.jsonl` (`entrypoint: remote_projects`), but the container is
reclaimed after inactivity, so TokenAtlas never sees it. `scripts/cloud_digest.py` is the shipping half of the fix.
The collector that imports what it ships is not built yet.

## What the script does

A `Stop` hook reads only the lines added since the previous run (a byte offset and a first-bytes fingerprint per file, so a
rewritten transcript starts over) from the main transcript and any `<session>/subagents/agent-*.jsonl`, reduces them to a
digest and appends it to a spool that mirrors the transcript layout (`<state>/projects/<project>/...`), so the spool
directory can be read as a Claude root. With `TOKENATLAS_CLOUD_URL` (https only, redirects refused) and
`TOKENATLAS_CLOUD_TOKEN` set it also POSTs the new lines (NDJSON, bearer token, 3 s timeout); a failed POST stays queued in
`<session>.pending.jsonl` and only the bytes that were sent are removed. Overlapping Stops take turns on a file lock. It
always exits 0.

The digest is **the same JSONL shape the Claude collector already reads**, minus all text. Assistant rows keep
`requestId`, `uuid`, `timestamp`, `sessionId`, `cwd`, `entrypoint`, `version`, `effort`, `message.{id,model,role,
stop_reason}` and an **allowlist of numeric usage counters** (including the 5m/1h cache-write split and per-iteration
counters); nothing else of `usage` is copied. A prompt typed by the person (decided by the collector's own rule) becomes an
empty user row so turn grouping still works; tool results, reminders, attachments and all content are dropped. So no new
record grain is needed: a `cloud` source can be one more Claude root deduplicated by the existing `requestId` rule.

## Measured on a real cloud session (this repo, 2026-11-20)

- Main transcript plus one advisor subagent transcript: 72 distinct requests, 2.0 MB of transcripts, 151 KB of digest
  (13x smaller).
- `why.collect_claude` on the transcripts and on the digest returns identical per-request tokens, model, project and
  thread kind.
- A second run sends 0 rows; a half-written last line is left for the next Stop.

## What is verified and what is not

| Question | Result |
| --- | --- |
| Transcript exists in the container with usage, session id, cwd, entrypoint | Yes (observed) |
| Stop payload carries `transcript_path` | Yes: the container's own Stop hooks (`stop-hook-git-check.sh`, `stop-hook-reply-gate.py`) read `transcript_path`, `last_assistant_message`, `stop_hook_active` |
| Transcript can lag the hook | Yes: the harness's own hook has a `caught_up()` wait for it. The offset design tolerates it (the next Stop sends the rest), but the last turn's usage can arrive one Stop late |
| A repo `.claude/settings.json` Stop hook fires in a cloud session | **Not verified.** Settings added mid-session were not picked up (no payload was written). Needs a fresh session started after the file is committed |
| Network reachability and secret readable by the hook | **Not verified**; depends on the environment's network policy and needs Magnus's sink choice |

## Hook configuration for the build ticket

User-level `~/.claude/settings.json` (a committed repo hook did not fire in TOKEN-206), all three events:

```json
{"hooks": {
  "Stop":         [{"hooks": [{"type": "command", "command": "python3 \"$HOME/.claude/tokenatlas/cloud_digest.py\"", "timeout": 5}]}],
  "SessionStart": [{"hooks": [{"type": "command", "command": "python3 \"$HOME/.claude/tokenatlas/cloud_digest.py\"", "timeout": 5}]}],
  "SessionEnd":   [{"hooks": [{"type": "command", "command": "python3 \"$HOME/.claude/tokenatlas/cloud_digest.py\"", "timeout": 5}]}]}}
```

Install `scripts/cloud_digest.py` at `~/.claude/tokenatlas/cloud_digest.py` (it is not part of the PyPI package), for
example by fetching it in the environment's setup script, which also has to put the settings file in place.

## Sending to the ingest service (TOKEN-209)

Set `TOKENATLAS_CLOUD_URL` (the `/v1/ingest` endpoint, `https://` or loopback only) and `TOKENATLAS_CLOUD_TOKEN`
(`tka_...`, minted with `cloud-ingest/admin/tokens.ts`). Without a URL the hook only spools. Registered events:
`Stop`, `SessionStart` and `SessionEnd` (a user-level hook in `~/.claude/settings.json` fires for all three; a committed
repo hook did not fire in TOKEN-206). Every event digests the new transcript lines and flushes only the current session's own queue.

- Each queued row carries `session` and `_path` (`""`, `subagents/agent-*.jsonl` or
  `subagents/workflows/wf_*/agent-*.jsonl`), and is sent with `X-TokenAtlas-Client: 2`.
- Rows leave the queue only on a per-line receipt of `accepted` or `duplicate`. `conflict`, `rejected`,
  `row_too_large` and `suppressed` are moved to `<state>/quarantine.jsonl` (capped at 1 MB) and counted;
  `quota` and anything unknown stay queued with a 5-minute back-off.
- **A queue is only ever filled and sent by its own session** (`<state>/<session id>.pending.jsonl`, the id validated). The hook
  never reads or sends another session's queue, so a URL or token change mid-session sends that session's own rows to the
  destination its owner chose, which is the intended behaviour. Queues of crashed or abandoned sessions are not recovered
  automatically; they stay in the state directory (an operator can resume that session or delete the file).
- Old rows missing `session` (first hook version) get it from the queue name; they are not otherwise re-validated against the
  receiver (known limitation). A receipt must carry exactly one result per line number, else the whole batch stays queued.
- `413` halves the batch, then quarantines a single row. `429`/`503` honour `Retry-After` (seconds or HTTP-date, up to 24 h) as one
  `retry_until` in `send-state.json`, merged with the larger value; even `SessionEnd` respects it. Other failures back
  off (30 s doubling to 1 h). `retry_until` is global across all sessions that share the state directory; when the shared state
  cannot be locked, the deadline is kept in `<state>/retry_until.fallback` (max-merged) and read by the next hook. Waits for the session lock and for the shared state stop at the hook's deadline.
- Only `SessionEnd` always waits for the transcript to settle (`TOKENATLAS_CATCHUP_SECONDS`, default 1 s) and keeps rescanning
  the main and subagent files while they grow (a half-written line completed late is caught); `Stop` waits only when it
  found nothing. The transcript checkpoint (offset plus a hash of the leading bytes read) is validated, read and renewed
  through one open file; checkpoints from before the hash length was recorded are still accepted.
- The state directory is created `0700` and its files `0600`. A `401/403` or `426` turns sending off (`<state>/WARNING.txt`) until the token or the script
  changes. All of it is kept in `<state>/send-state.json`, together with how many rows each session still has queued.
- The hook never exits non-zero and stays inside a 4.5 s budget of the 5 s limit.

## Pulling into the local history (TOKEN-210)

`tokenatlas sync-cloud` (and `tokenatlas refresh --all --cloud`, opt-in so an outage never blocks an ordinary refresh) pulls
`/v1/events` and imports the rows as one more Claude root.

- Configure `TOKENATLAS_CLOUD_READ_TOKEN` (a `read` token) and either `TOKENATLAS_CLOUD_URL` (the ingest URL; the events URL is
  derived from it) or `TOKENATLAS_CLOUD_PULL_URL`. `https://` only (plain http only for loopback); redirects are refused.
- State lives in `cloud/` next to the history database. Known limitation: two history databases in the same directory share that
  one cloud store (events, cursor and transcripts), so a report for the second can show cloud coverage it has not imported itself;
  keep each history database in its own directory. `events.sqlite3` holds every event once by `dedupe_key`, and the cursor commits in the same transaction as
  each page. The directory is private (0700, owned by you, never a symlink) and its files are 0600. A page that arrives cut
  short (the connection closed before `Content-Length`) is an error and does not move the cursor.
- Do not delete the store to recover: it can hold events the service has already expired, and a full re-pull only returns what
  the service still retains. A busy, full or unwritable store has its own message; for a damaged one, copy the directory aside first.
  If the transcripts cannot be rebuilt, `sync-cloud` fails and the next run retries; the stored events are never lost.
- `sync-cloud` exits non-zero when the import is `partial` or `missing`, like `refresh`; `refresh --all --cloud` stays best-effort.
- A `410` (storage reset or rows deleted) drops the cursor and re-pulls from zero; the event table absorbs the overlap.
  When the last pull is older than `TOKENATLAS_CLOUD_RETENTION_DAYS` (default 90) the result carries a warning.
- Rows are untrusted: ids and paths are validated, rows are reduced to the same allowlist the hook uses, and a cloud `cwd`
  is rewritten to a `cloud:<folder name>` label, so it never reaches local project or git discovery.
- Cloud requests merge by request id, so a Mac and a Pi that both pull (and then exchange snapshots) count them once. Known
  limits: there is no shared origin id yet, so the machine shown for a cloud row is whichever copy wins the merge, and a row
  with neither `requestId` nor `message.id` (the receiver allows it; the hook always sends one) would be counted per machine.
  On a case-insensitive filesystem two session ids that differ only in case share a transcript file.
- The report's coverage section shows a cloud line: sessions seen, rows, the latest event and the last pull. Sessions that
  never sent anything are invisible to it.

## Per-session coverage check (TOKEN-212)

A container can die before the final flush, and a quiet tail looks like a lost one, so completeness cannot be proven from
the rows alone. What can be seen: the hook ships a genuine user prompt and assistant rows with their `stop_reason`, never the
tool results between them. A session whose last main-transcript row is a prompt, or an assistant row that stopped for
`tool_use`, ends on a prompt or tool call with nothing after it. That means one of: the person interrupted it, it is still
running, or its final rows were lost; the rows cannot tell which. `tokenatlas doctor --json` lists those session ids under
`cloud.incomplete_sessions` (the 20 most recently active); the report (HTML and `report --json`) shows only the count, never ids.
A store from before the terminal-pull time was recorded reports no gaps until its next complete pull. Sessions quiet for under 2 hours are not counted (rows ship only at a Stop, so a long turn is silent); the 2 hours are measured at
the last pull that reached the end of the server's rows, so reopening a report never creates a gap. Any pull that brings rows, or
restarts from zero after a `410`, withdraws the count until a later pull sees the end again, a lost tail after an intermediate row is invisible, a session that ends cleanly is only
"no gap seen", and a session that never sent anything cannot be seen at all.

## Claude Code OpenTelemetry ingest (`/v1/otel`, TOKEN-271, TOKEN-272)

When a cloud or CI environment can export OTLP/HTTP JSON instead of running a Stop hook, `cloud-ingest` accepts
Claude Code telemetry directly on:

- `POST /v1/otel`
- `POST /v1/otel/v1/metrics`
- `POST /v1/otel/v1/logs`

Configure Claude Code with an `ingest` bearer token (`tka_ingest_...`). **Enable only one exporter** — do **not**
enable both `OTEL_LOGS_EXPORTER=otlp` and `OTEL_METRICS_EXPORTER=otlp` against `/v1/otel` simultaneously, or requests
without a shared `request_id` can be counted twice:

**Option A — Logs (preferred, carries `request_id` per API request):**

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_METRICS_EXPORTER=none
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT="https://<your-worker-host>/v1/otel"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer tka_ingest_..."
```

**Option B — Delta metrics:**

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_METRICS_EXPORTER=otlp
export OTEL_LOGS_EXPORTER=none
export OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT="https://<your-worker-host>/v1/otel"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer tka_ingest_..."
```

Notes:

- `OTEL_EXPORTER_OTLP_PROTOCOL=http/json` is required (`application/x-protobuf` is rejected with HTTP 415).
- `OTEL_EXPORTER_OTLP_HEADERS` accepts both `Authorization=Bearer tka_ingest_...` (literal space) and
  `Authorization=Bearer%20tka_ingest_...` (percent-encoded space; Claude Code's OTel exporter does not percent-decode
  header values before sending them, so `cloud-ingest` accepts both forms while keeping strict token parsing).
- In Claude Code cloud environments, `OTEL_*` variables are stripped before reaching the Bash tool shell (only
  Claude Code itself sees them). Check `/tmp/claude-preload.out` inside the container when debugging exporter errors.
- Stop-hook digest (`scripts/cloud_digest.py`) remains the primary cloud ingestion path and OpenTelemetry is the backup
  for redundancy; overlapping rows with the same `request_id` are deduplicated during `tokenatlas sync-cloud`.
- Cumulative sum metrics (`aggregationTemporality: 2`) and records missing a valid `timeUnixNano` are skipped so retries
  and flushes are never double-counted or given nondeterministic dedupe keys.
- Only `claude_code.token.usage` metric data points (`type`: `input`, `output`, `cacheRead`, `cacheCreation`, `model`,
  `session.id`) and `claude_code.api_request` log records (`model`, `input_tokens`, `output_tokens`, `cache_read_tokens`,
  `cache_creation_tokens`, `session.id`, `request_id`) are accepted. No prompt, response, or arbitrary text attributes
  are stored.
- Rows are normalized into Claude-compatible digest rows with `entrypoint: "claude-otel"` (any incoming `entrypoint`
  attribute is ignored) and deterministic `dedupe_key`s. When `request_id` is present, metrics and logs for the same
  `(session, request_id)` omit `kind` from their seed so they converge to the same `uuid`/`dedupe_key`.
- When `tokenatlas sync-cloud` imports OTEL rows alongside local transcripts, matching `request_id` rows merge cleanly
  and local transcript metadata (including `entrypoint: None`) wins over `claude-otel` regardless of file order or
  slight timestamp skew.

## Antigravity cloud digest shipping (TOKEN-234)

`scripts/antigravity_cloud_digest.py` spools text-free Antigravity digest rows under
`<state>/brain/<cid>/.system_generated/logs/transcript.jsonl` and, when `TOKENATLAS_CLOUD_URL` (`https://` or loopback
`http://` only, redirects refused) and `TOKENATLAS_CLOUD_TOKEN` are set, ships them to `/v1/ingest` with
`harness: "antigravity"`.

- Uses the same safety controls as `scripts/cloud_digest.py`: per-session pending queue (`<cid>.pending.jsonl`),
  `413` batch halving, `429`/`503` `Retry-After` global backoff, `401`/`403`/`426` circuit breaker, quarantine cap
  (1 MB), 0700/0600 permissions, bounded runtime (4.5 s), and always exits `0`.
- `cloud-ingest` validates `harness: "antigravity"` strictly (allowlisted counters, IDs, models, `origin`, `cwd`, and
  fixed-vocabulary sanitized `429 RESOURCE_EXHAUSTED` quota-error markers; zero free text).
- `tokenatlas sync-cloud` reconstructs pulled Antigravity rows under
  `<cloud-state>/antigravity/brain/<cid>/.system_generated/logs/transcript.jsonl` (with `origin: "antigravity-web"` by
  default and `cwd` rewritten to `cloud:<folder>`) and imports them via `history.refresh('antigravity', ...)`.

## Codex Cloud digest schema & upstream access boundary (TOKEN-267)

ChatGPT / Codex Cloud web tasks do not currently expose a documented public per-task token-usage API or webhook for
external collectors. TokenAtlas therefore does **not** scrape authenticated web UIs or private endpoints.

Instead, TokenAtlas defines a strictly text-free digest schema and importer (`origin="codex-cloud"`) in
`tokenatlas/why.py` (`codex_cloud_digest_row`, `collect_codex_cloud_digest`) and `tokenatlas/cloud_sync.py`
(`clean_codex_cloud_row`, `_codex_rollout_lines`):

- Allowlisted fields: `timestamp`, `input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens`,
  `reasoning_output_tokens`, `session_id`, `task_id`, `turn_id`, `request_id`, `response_id`, `model`, `effort`,
  `service_tier`, and `cwd` (rewritten to `cloud:<folder>`).
- All prompt, patch, diff, message, and response text is dropped.
- Each normalized row carries a deterministic SHA-256 `dedupe_key` (`codex_cloud_dedupe_key`) so repeated imports are
  idempotent.
- Pulled `harness: "codex"` cloud events are reconstructed under `<cloud-state>/codex/sessions/rollout-<session>.jsonl`
  and imported via `history.refresh('codex', ...)`.

## Standalone Gemini CLI collector (TOKEN-284)

TokenAtlas registers `gemini` as a standalone harness reading `~/.gemini/tmp/*/chats/session-*.json` (override base
directory with `GEMINI_CLI_HOME`). Paths containing any component starting with `antigravity` (case-insensitive) are
strictly excluded so Antigravity logs under `~/.gemini/antigravity*` are never double-counted.

Token normalization follows Gemini API semantics while preserving TokenAtlas's invariant that reasoning is a subset of
output and never added twice:

- `promptTokenCount` (Gemini CLI `input`) includes `cachedContentTokenCount` (`cached`), so
  `fresh_input = max(0, promptTokenCount - cachedContentTokenCount)` and `cache_read = cachedContentTokenCount`.
- `thoughtsTokenCount` (`thoughts`) is separate from `candidatesTokenCount` (`output`) in Gemini 2.5+, so
  `output = candidatesTokenCount + thoughtsTokenCount` and `reasoning = thoughtsTokenCount`.
- Total matches exactly: `fresh_input + cache_read + output == promptTokenCount + candidatesTokenCount + thoughtsTokenCount`.

## ChatGPT unified meter & Analytics boundary (TOKEN-299)

ChatGPT / Codex accounts now show a single unified usage meter (*"One usage meter across all of ChatGPT"*) shared across
both ChatGPT web/app chats and Codex CLI/Desktop/Cloud. The ChatGPT *Usage & billing -> Analytics* page breaks usage
down by feature (`Chats`, `Subagents`, etc.) and per-chat `% of 5h limit` / `% of weekly limit`.

Decision: TokenAtlas treats ChatGPT web/app chats as an **explicit external boundary** and does **not** scrape
authenticated web UIs or private endpoints. When Codex `team` meters from local `rate_limits` trail the ChatGPT UI by
1–4 percentage points, the difference typically reflects ChatGPT chat usage on the same shared meter. Revisit only if
OpenAI exposes a documented public API or structured Analytics export format.
