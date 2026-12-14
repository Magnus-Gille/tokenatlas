# TokenAtlas for coding agents

Start with `tokenatlas --help`, then `<command> --help` for examples and defaults.
Supported `--harness` values are `claude`, `codex`, `pi`, `opencode`, and `antigravity`.
Analytics are offline. Put `--db /absolute/path/history.sqlite3` **before** the
command to select a database; otherwise the default is
`$XDG_STATE_HOME/tokenatlas/history.sqlite3` (`~/.local/state` when unset).

Use `--json` on reporting/configuration commands, including `doctor`, `refresh`,
`report`, `usage`, `activity`, `collect`, `rate`, `snapshot`, `import`, `open`, `show`, `schedule`,
`plan`, `profile`, `quota`, and `upgrade`. For nested commands put it after the
leaf, e.g. `quota show --json` or `quota history --json`. `statusline` is deliberately a terminal/stdin
protocol (and can wrap another command); it is not a JSON analytics endpoint.
`statusline --setup` prints a configuration snippet, without editing settings.

## Tasks → commands → fields

| Task | Command (append `--json`) | Fields to read |
|---|---|---|
| Read changed logs | `refresh --all` | `status`, `harnesses[]` with statuses/counters; absent harnesses are normal |
| Costliest turn on a day | `top -n 1 --start 2026-10-03 --end 2026-10-04` | Read `prompts[0].cost`, `cost_complete`, `total_tokens`, `first_ts`, `last_ts`, `session`, `turn_id`, and `project_id`; `total_prompts` confirms the ranked population |
| Cost by project in a week | `top -n 10000 --start 2026-09-21 --end 2026-09-28` | Sum non-null `prompts[].cost` by `project_id`; qualify each sum with `cost_complete`, and check `total_prompts`, `unattributed_observations`, and `by` for truncation/unattributed usage |
| Compare two days' priced costs | `insights --start 2026-10-03 --end 2026-10-04` (repeat for next day) | Read `window`, request counts, and `facts[]` where `id == "cost_parts"`: `values.priced_cost`, `values.parts[]`, `price_assumptions`, `values.unpriced_requests`, and `values.unpriced_share` |
| Why is a harness missing? | `doctor` | `roots.<harness>` (`claude`, `codex`, `pi`, `opencode`, `antigravity`; `path`, `source`; `roots.antigravity.paths[]` lists every surface refresh reads: App, CLI, IDE), `imports[]` (`harness`, `status`, `errors`), `files_by_harness`, `notes` |
| Count observations / group usage | `report --start 2026-10-03 --end 2026-10-04 --timezone UTC` | `totals.observations`, `groups.project_id`, `buckets`, `coverage_complete` |
| Session and linked children | `session claude:SESSION_ID` | `root`, `root_key`, `total`, `models`, `coordination`, `efficiency`, `unassigned` |
| Find rateable threads | `rate claude:SESSION_ID` | `root_session`, `threads[]` (`key`, `models`, `tokens`, `cost`) |
| Record an outcome | `rate claude:SESSION_ID --unit task-1 --thread claude:agent:AGENT_ID --outcome pass` | `root_session`, `unit`, `threads`, `outcome`, `note`, `ts`, `v` |
| Existing report location | `show` with `TOKENATLAS_NO_BROWSER=1` | `html`, `shown: false`, `age_seconds` (no history read or rebuild) |
| Build a report without a browser | `report --html /tmp/report.html` | `html`, `observations`, `privacy`; conditional skips instead have `skipped`, `reason` |
| Refresh and build, headless | `open --no-browser` | `html`, `observations`, `privacy` (or `skipped`, `reason`) |
| Scheduled collection | `collect --no-report` | `steps[]` (`name`, `exit_code`, `ok`, optional `skipped`), `skipped`, `diagnostics` |
| Fixed context overhead | `overhead --refresh` | `harnesses`, `chars_per_token`, `token_basis` |
| Export / merge history | `snapshot /tmp/history.sqlite3`; `import /tmp/history.sqlite3 --label laptop` | `snapshot`, `machine`, `schema_version`; import: `new`, `merged`, `skipped`, `source_machine`, optional `warning` |
| Local plan / provider labels | `plan show`; `profile provider show` | `plans`, `local_providers` |
| Usage at a glance (meters, token mix, harness × model) | `usage --days 7` | `window` (`start`, `end`, `timezone`, `default_range` true when no range was given and the last 7 days apply, `first_event`/`last_event` of the whole history), `meter_notes[]` (`harness`, `note`: why a harness seen in the range has no meter row, e.g. Pi and OpenCode have no vendor meter, Antigravity has no continuous one (a row appears after a logged 429)), `meters[]` (`state`, `used_percent` (null when awaiting a new reading; then `last_used_percent`), `resets_at`), `totals` (`tokens`, `token_shares`, `cost_by_class` (`usd`, `shares` 0-1 of list price per token class, `complete`: false means the shares cover the priced part only), `cost`, `cost_complete`), `harnesses[]`, `models[]` (`token_share`, `cost_share`, `price_status` = `priced`/`free`/`local`/`missing`/`partial`, `price_status_counts`, `cost_by_class`), `threads.rows[]` (root sessions with `model_mix`, `efforts`, `service_tiers`, `surfaces`, optional `quota_share_5h`/`quota_share_7d`, plus `unassigned`), `by_project[]`, `antigravity_buckets`, with `--window 5h|7d` also `windows[]`/`windows_skipped[]`, with `--titles` also `title`/`made`/`context_turns`, with `--activity` also `activity`, with `--history` also `quota_history`, with `--messages` also `messages`; shares are of what tokenatlas saw, meters are account-wide |
| Tool, MCP/plugin, skill & LOC activity | `activity --days 30` | `by`, `timezone`, `coverage` (`turns_read`, `turns_sampled`, `turns_total`, `unreadable_turns`), `totals` (`tool_calls`, `plugin_calls`, `skill_calls`, `lines_added`, `lines_removed`, `net_lines`, `edits`, `edits_with_lines`, `lines_partial`, `tokens_per_loc`, `cost_per_loc`), `plugins[]`, `skills[]`, `tools[]`, `loc_by_harness[]`, `buckets[]`, `notes` (schema `tokenatlas.activity/1`; local logs only, numeric/sanitized names only) |
| Quota budgets | `quota show` | `derived`, `automatic`, `readings`, `budgets`, `invalid_entries` |
| Cache spend, by harness | `cache --days 30 --json` | `by_harness[]` (`cache_model`, `status` `analysed`/`not_applicable`, `reason`), `causes[]` (`cause`, human `label`, `requests`, `cost_usd`, `share_of_cost`), `recache_cost_usd`, `implicit_cache` (Antigravity; same cause and cost keys) (schema `tokenatlas.cache/1`) |
| Historical 5h & weekly plan windows | `quota history --days 30` | `five_hour[]`, `weekly[]` (each with `harness`, `account`, `plan_type`, `window`, `window_start`, `resets_at`, `peak_used_percent`, `status`, `requests`, `total_tokens`, `cache_read_share`, `cost`, `cost_complete`, `by_feature`, `by_surface`, `top_threads`), `notes` (schema `tokenatlas.quota_history/1`) |
| Scheduler state, no installation | `schedule --status` | Platform scheduler receipt; `--dry-run` previews installation/removal |
| Check an available upgrade | `upgrade --check` | `current`, `target`, `installation`, `status`, `details` (explicit network operation) |

These are **list-price estimates, not bills**. Unknown/unpriced cost is `null`,
not zero. Incomplete costs can be lower bounds. Project sums above cover attributed
turns only, not unattributed usage. `report` token totals are not cost totals.
Use exact `project_id` values for project filters, not directory basenames.
`rate` outcomes are `pass`, `partial`, `redo`, `wrong`; only returned thread keys
are rateable (the root is coordination). Listing and recording are noninteractive.
`report --agent VALUE` matches the stored agent label or name exactly. For Claude
transcripts, `attributionAgent` is preferred and `agentId` is the fallback when
the label is absent. The path-derived Claude agent ID is exposed through the
session/rate thread key instead; run `rate claude:SESSION_ID --json` to discover
keys such as `claude:agent:AGENT_ID`, then use that key with `rate --thread`.

Dates are ISO 8601, e.g. `2026-10-03`, `2026-10-03T14:00`, or
`2026-10-03T14:00Z`. Start is inclusive, end exclusive. Without an offset,
`top` uses UTC; `report` uses `--timezone` (default Europe/Stockholm), and
`insights` uses `--timezone` (default UTC). Prefer explicit `Z` for comparisons;
resolve “yesterday”/“this week” yourself. Every text view prints its window and timezone
in its first lines (`usage`: local time, last 7 days unless a range is given; `top`/`insights`: all history,
UTC; `top` shows its times in Europe/Stockholm and says so); `top --json` and `insights --json` carry the same
as `window` (`timezone`/`range_timezone`, `first_event`, `last_event`). When a range holds no data but the
history does, the command exits 4 (`no_data`) with the message `No data in this range. Last data: <date>; try
--start <date>` and `first_event`/`last_event` in `error.details`; `usage` with a plan meter still prints.
The `insights` token-efficiency window ends at the latest collection or request (`snapshot`), not at the time of the command. `insights --days 7` means a trailing
seven-day window ending now, not a calendar week.

## Units and cost shape

Conventions for every `--json` field (TOKEN-251). Additive: old keys keep their names and values.

- **Money:** `cost_usd`, a float in USD list price, `null` when unknown (never 0). Where a result carries only non-USD prices there is no `cost_usd`.
- **Time:** durations are seconds with an `_s` suffix (`last_snapshot_age_s`, `duration_s`); timestamps are ISO 8601 strings.
- **Energy:** `*_mwh` is milli-watt-hours (1 mWh = 0.001 Wh, not megawatt-hours); `*_wh` is the same value in watt-hours.
- **Shares and ratios:** 0-1 (`share`, `*_share`). `*_percent` is an explicit 0-100 percentage (plan meters, `used_percent`).

Deprecated aliases, kept for at least this release (no value changes; removal needs a schema-version bump and a changelog entry):

| Deprecated | Use |
| --- | --- |
| `cost` (float in `usage`, `top`, `activity`, `insights`; `{"USD": x}` map in `session`, `rate`, `overhead`) | `cost_usd` |
| `penalty_cost_usd` (`cache`) | `cost_usd` |
| `mid_mwh`, `low_mwh`, `high_mwh`, `parts[].mwh` (milli-watt-hours) | `mid_wh`, `low_wh`, `high_wh`, `parts[].wh` |
| `doctor.last_snapshot_age` (seconds) | `last_snapshot_age_s` |
| `show.age_seconds` | `age_s` |
| `overhead` `fixed_share_of_input.pct`, `.median_session_pct`, `fixed_cost_share.pct` (0-100) | `.share`, `.median_session_share`, `fixed_cost_share.share` (0-1) |

## Number labels

Labelled commands (`top`, `session`, `report`, `cache`, `insights`, `overhead`) add a top-level `labels` object: `fields` maps each numeric path to its default label
(`logged`, `derived`, `estimate`, `lower_bound`, `unknown`); `[]` is a list element and `*` any key. A row adds
`labels: {"cost": "unknown"}` only where it differs from the default (a null value is `unknown`, an incomplete cost is
`lower_bound`); results with recursive or repeated structure add `labels.patterns` (an ordered list of `[regex, label]` pairs, `re.search` on the normalised path, first match wins; a node-level `labels` override beats a pattern) and `labels.overrides` holds overrides for the result's own top-level fields. Labels never change a value. Definitions are in the README, "Number labels".

## Output and errors

Every JSON result/error has `schema: "tokenatlas.<command>/1"` (nested commands
use their parent name, e.g. `tokenatlas.quota/1`). Existing fields are retained;
new fields may be added. Ignore unfamiliar fields; reject unsupported schema
versions. A field rename/removal or meaning change requires a schema-version
change and a **breaking-change entry in the CHANGELOG**.

| Exit | Meaning | `error.code` |
|---|---|---|
| 0 | Success (including an unchanged report or a busy collection skipped safely) | — |
| 1 | Internal/runtime failure, including a partial refresh | `internal` |
| 2 | Invalid options, dates, values, or combinations | `usage` |
| 3 | Missing session, thread, database, report, snapshot, or requested source | `not_found` |
| 4 | No observations match an analytics range/filter | `no_data` |
| 75 | The history database is locked by another writer; retry shortly | `locked` |

With `--json`, errors go to stderr, not stdout:

```json
{"schema":"tokenatlas.session/1","ok":false,"error":{"code":"not_found","message":"no session 'x' in history","hint":"See tokenatlas session --help."}}
```

`error.hint` is always present; `error.details` may carry source statuses or
collection step results/diagnostics. Results go to stdout, progress to stderr.
Collection's JSON mode embeds its diagnostics in the receipt/error details to
keep both streams machine-readable; human collection logs go to stderr.
Installer progress can precede the final error JSON line on stderr.
A filtered empty `report` exits 4 without writing HTML. An **unfiltered** empty
report can be built successfully to show source availability. Doctor can run
before the first import. POSIX signal termination can still use conventional
128+signal exit statuses.

## Stable `top` and `insights` fields (schema 1)

`top` has `schema: "tokenatlas.top/1"`, `by`, `total_prompts`,
`unattributed_observations`, and `prompts[]`.
Each turn contains:

- Identity: `harness`, `session`, `turn_id`, `thread_kind`, `machine`,
  `project_id`, `project_label`, `plan` (`unknown`/`mixed` are explicit labels).
  A turn is identified by `harness` + `session` + `turn_id`: some harnesses (Antigravity: `step:0`) number turns per session, so `turn_id` alone is not unique.
- Timing: `first_ts`, `last_ts`, `duration_s` (observed span, not active time).
- Work: `models`, `requests`, `subagent_requests`, `subagents` (every subagent-thread row in the turn, orphans included), `rolled_up_requests`, `rolled_up_subagents` (only rows bound to a parent turn, subagents counted by distinct thread), `tokens`
  (`fresh_input`, `cache_read`, `cache_write`, `output`, `reasoning`),
  `total_tokens` (excludes reasoning to avoid double counting).
- Estimates: `cost` (USD priced sum or null), `cost_complete`, `credits`,
  `credits_lower_bound`, and `quota_share` (null when no quota share is known);
  `limit_hit` is added only to matched turns.
- Continuation: `interrupted`, `stopped_request_at`, `resume` (nullable, quoted command). `interrupted` is `null`, never `false`, for a
  harness that does not log a stop (Antigravity): unknown is not zero, and `stopped_request_at` is then `null` too.
- Plan: `plan` and `plan_source` (`observed` from the logs, `manual` from `plan set`, `n/a` for a harness with no plan concept (Pi, OpenCode),
  `none` when a plan is missing, `mixed`; `null` when the rows never carried the key).
- `capabilities` (top level of every command that reports per-harness data): per harness `interrupt_logged` (null: not logged),
  `plan_meter`, `plan_source` (`snapshot`, `manual`, `n/a`), `credits`, `cache_model`, `overhead_components`, `edits_shell_counted`
  and, in local output only, `resume`. The shared (redacted) report carries the same map without `resume`.
- What the text view shows, as fields: `inputs` (count), `activity` (`shell`, `edits`, `web`, `subagents`; each null where the
  harness log cannot be read) and `context_source` (`stored`, `logs` or null). Without `--keep-text` they are read now from this
  machine's local logs for the first 50 listed turns only (`context_source: "logs"`, nothing stored; remote, unreadable or later turns give nulls).
  The text view prints the same counts. `title` and `final` are text and therefore opt-in: they appear only with `--with-text`
  (`final`, the last assistant message, only from the kept store, `--keep-text`; otherwise null).
- Opt-in additions: `title`, `final`, `text`, `context` with `--with-text`; top-level `text_store`
  with `--keep-text`. Text retention is off by default. `--forget-text` instead
  returns a `forgotten` path receipt.

`insights` has `schema: "tokenatlas.insights/1"`, `window.start/end`,
`requests`, `priced_requests`, `unpriced_requests`, `ambiguous_requests`,
`incomplete_requests`, `price_table.retrieved_on`, `big_turn`, `facts[]`,
`subscriptions`, and `token_efficiency`. Identified request counts exclude
ambiguous identities; `ambiguous_requests` reports those separately.

Each cost fact has `id`, `title_key`, `values`, `params`, `provenance`,
`computation_key`, `assumption_keys`, `computation`, `assumptions`, and
`price_assumptions`. `values` carries the fact's numbers and, where applicable,
`lower_bound`, `lower_bound_requests`, `ambiguous_requests`, and
`incomplete_requests`; `params` carries the matching evidence counts. For
`id == "cost_parts"`, `values` includes `priced_cost`, `parts[]` (each with
`part`, `cost`, and `share`), `requests`, `priced_requests`,
`unpriced_requests`, and `unpriced_share`. Select facts by `id`, never their
position or translated text. Fact populations can overlap: do not sum
different facts' costs.

`subscriptions` has `plans[]` (each with `plan`, `label`, `observations`,
`turns`, `cost`, `priced`, `unpriced`, and `lower_bound`) and a `note` about
overlapping turn counts. `token_efficiency` contains `schema_version`,
`window`, `previous_window`, `settings`, `filters`, `coverage`,
`previous_coverage`, `totals`, `facts`, and `scenarios`; an opt-in
`scenario` is added only when requested and is hypothetical arithmetic, not a
prediction of savings. Its `facts[]` entries expose `id`, `formula`, `unit`,
`numerator`, `denominator`, `share`, `complete`, `values`, and `provenance`.

## Side effects and evaluation

`open --no-browser` and `show --print-path` print **only the path** to stdout
unless `--json` is also supplied, in which case they return a receipt.
`TOKENATLAS_NO_BROWSER=1` has the same effect for both commands. `open` still
refreshes/builds; `--no-refresh` skips only refresh. `show` never builds anything.
Default browser behavior is unchanged. Upgrade requires `--yes` with `--json` or without a TTY;
no command prompts an agent to rate or select a thread.

The reproducible ten-task synthetic fixture, baseline, and independent model
evaluation protocol are in [agent-eval.md](agent-eval.md). A deterministic
baseline is **not** a model usability score.

### Nested insight evidence

Fact-specific `values` are keyed by the fact `id`. Model cost comparisons use
`models[]` (`name`, `cost`, `share`, `priced_requests`), optional `other`,
`priced_cost`, `ladder_models`, and `ladder[]` (`name`, `cost`, `actual`). The
ladder compares the same observed tokens with alternative prices; it does not
predict different model behavior. Context evidence uses `harnesses[]`
(`harness`, `requests`, `median`, `p90`) and `excluded_requests`. Premium facts
compare `actual` with `standard`, reporting `premium` or `extra`, `tiers`, and
`incomplete_left_out`. Turn facts may add `threshold`, `attributed_cost`,
`median_requests`, `unattributed_requests`, `unpriced_turns`, and
`partly_priced_turns`. Subagent cost uses `subagent_cost` and `total_cost`.

Credit evidence distinguishes `credited_requests`, `openai_requests`,
`unrated[]`, `unrated_requests`, `nonstandard`, `nonstandard_requests`,
`unknown_token_requests`, and `cache_write_requests`; unsupported observations
are not guessed. Limit evidence uses `count` and `limits[]` (`limit`, `harness`,
`count`). Quota evidence uses `window_minutes`, `considered`, `turns[]`
(`cost`, `percent`, `lower`, `upper`, `label`, `harness`), `observed_turns`,
and `estimated_turns`.

The energy fact is a proxy, not measured electricity: `mid_mwh`, `low_mwh`,
`high_mwh`, `parts[]` (`part`, `mwh`, `share`), `unweighted_requests`, `tiers`, and (TOKEN-256) `fallback_requests`, `fallback_share`, `factor_sources` (requests per source) (harness and model names stay out of the fact; the report payload carries `factor_sources` per model). `factor_source` is `tier`, `vendor:<name>:<date>` (Gemini: Google's 0.24 Wh median prompt; GPT: OpenAI's 0.34 Wh average query) or `fallback` (factor 1.0, no published data). All of it is an estimate.
Its formula parameters `e_in`, `e_out`, `e_cr`, and `e_cw` are the fresh-input,
output, cache-read, and cache-write coefficients; `factor` expresses the
uncertainty range. `m_haiku`, `m_sonnet`, and `m_opus` are tier weights, `f_google` and `f_openai` the vendor-derived factors and `ref_mwh` the reference-prompt energy they are scaled against;
`tiers` counts observed `haiku`, `sonnet`, and `opus` tiers. Other fact `params` include `retrieved`, `ambiguous`, `incomplete`, and
`lower`. Each `price_assumptions[]` entry has `key`, `text`, and `requests`.

Efficiency `window` fields include `snapshot`, `timezone`, and `partial`;
`settings` contains `top_n`, `context_threshold`, and `contributor_limit`.
`coverage` and `previous_coverage` include `synthetic_excluded`,
`incomplete_requests`, `unlinked_requests`, `rolled_up_requests`, and
`derived_requests`. Summary objects report `requests`, token counters,
`missing`, `known_tokens`, `known_input`, and `complete`.

Efficiency fact values include `top_turns[]` with pseudonymous `turn` and the
summary fields. Concentration adds `top_n`, `turns`, `unlinked`, and
`auto_review`. Context volume adds `threshold`, `eligible_requests`,
`excluded_unknown_input`, `median`, `p90`, and `large`. Delegation separates
`main`, `subagent`, `auto_review`, and `other`. Change evidence contains
`previous`, `projects[]` (`project`, `current`, `previous`, `delta`), `turns[]`
(`turn`, `current`, `previous`, `delta`), and `comparison`:
`equal_elapsed_windows`. Contributions are bounded by `contributor_limit`.

`scenarios.populations` contains `large_context_input` and `subagent_input`.
`overlap` warns that these populations can overlap; `semantics` identifies
hypothetical arithmetic. An explicit `scenario` also includes `population`,
`percent`, `input_tokens`, and `hypothetical_reduction`, together with its
`formula` and completeness. It is not a forecast of cost or token savings.
