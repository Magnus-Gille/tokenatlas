# Changelog

All notable changes to this project are documented in this file. The project follows Semantic Versioning.

## [Unreleased]

## [1.40.0] - 2026-12-30

### Added

- `mistral-vibe` harness importer (`~/.vibe/logs/session/unified/*/meta.json` and `$VIBE_HOME`, content-blind, normalizes `cached_input_tokens`, prices `local` provider at `$0`, reported in `tokenatlas doctor`) and `tokenatlas hybrid` net-savings CLI/module (`--days`, `--start`, `--end`, `--project`, `--ref-model`, `--pad-minutes`, `--json`) pairing local delegation work with concurrent L1 cloud overhead in the same repository (TOKEN-317, TOKEN-318).
- `tokenatlas doctor`: read-only report of Codex forks booked on their parent session (TOKEN-222).
- Heimdall Code Health producer workflow and 4 repo-specific code-quality metrics (`TOKEN-306`, `TOKEN-307`, `TOKEN-312`) plus `ruff` + `mypy` CI checks (TOKEN-313, TOKEN-314, TOKEN-315, TOKEN-316).
- `tokenatlas actions` and a "Next actions" report section: three rules (`split_big_turns`, `compare_fast_tier`, `compare_models`) that turn cost facts into evidence-linked, copy-ready experiments in Swedish and English, deterministic and with explicit thresholds; no savings estimates, no private text in prompts. New `actions` view section (TOKEN-106).
- `tokenatlas outcomes` and a "Cost per outcome" report section plus a `rated_outcomes` insights fact: cost and count per rated outcome across all sessions, the share of rated cost that was redo or wrong, cost per pass, per model and harness, always with the coverage of the rated sample (TOKEN-95). Turn cards show the worst outcome rated among their threads. New `outcomes` view section (`outcomes_known` marker keeps older saved views showing it).
- `quota show` flags Claude automatic-budget points whose window overlaps Anthropic's holiday "2x" limits (21 Dec 2026 to 3 Jan 2027 US Pacific time, per third-party reports; unconfirmed which limits changed) and keeps them in the budget; bumps `CACHE_VERSION` to `4` (TOKEN-305).
- `quota show --used --resets ...` for Claude now ends with the exact `quota snapshot` command that records the reading, so the Claude desktop app (which writes no readings) can still feed automatic budgets fresh points (TOKEN-305).
- Extend lightweight provenance badges (`logged`, `derived`, `estimate`, `lower_bound`, `unknown`) to the remaining major report cards, tables, and charts (daily/over-time chart legend, model/project/harness/effort breakdown, costliest turns, plan facts, usage by client, work/project breakdown, sessions, energy card, and calendar months) using existing completeness flags without changing the report data format (TOKEN-28).
- Add per-event price-status reasons (`local_provider`, `missing_tokens`, `no_list_price`, `incomplete`) and safe deep links to rendered turn cards or numeric session anchors (falling back to `unlinked`) on the report event timeline, with full `sv` + `en` parity and zero raw paths or session IDs in shared reports (TOKEN-179).
- Live progress on stderr terminals now shows ETA (from row/file count ratio or an explicit prior-duration estimate, formatted as seconds or `NmSSs` and hidden on overrun) and live sub-step details/row counts during `Read history` (`strings`, `sources`, `decoding`, `filtering`, `sorting`, `resolving projects`, `limit events`, `subscriptions`) while keeping non-TTY, `TOKENATLAS_PROGRESS=1`, and `--json` stdout unchanged (TOKEN-232).
- Optional order-of-magnitude US-grid water and CO2e reference estimates inside the energy card's collapsed "How it is computed" disclosure and as additive `environmental_reference` fields on the `energy` insight fact and report payload: direct water `0.3–1.1 L/kWh`, indirect water `2.0–3.8 L/kWh` (reported separately and NOT summed), and location-based CO2e `0.45–0.52 kg/kWh`, with explicit US-grid, datacenter, and hydropower caveats (TOKEN-247).
- Zero-cache-read sensitivity scenario (`no_cache_mid_mwh` / `no_cache_energy_wh`, OpenAI-style boundary where cache-read tokens carry zero energy) alongside the unchanged default estimate in `energy.py`, `insights.py`, and the energy card disclosure, plus a cross-study constant comparison table (OpenAI 2026, Google 2025, Oviedo 2025–2026, Samsi 2023) in `docs/energy-constants.md` (TOKEN-233, TOKEN-245).

### Changed

- `tokenatlas collect` performance improvements: price records once, one-pass cache analysis, and top-k prompt selection (TOKEN-204).
- Cached `tokenatlas quota show --used --harness claude` reads only its active window instead of scanning full history (TOKEN-309).

### Fixed

- Sibling git worktree containers (`<repo>-worktrees/<branch>`) now roll up to their parent repository in both `projects.locate` (even for deleted worktrees) and `projects.Resolver`, and `tokenatlas hybrid` honors `--days`/`--start`/`--end`/`--project` filters consistently (TOKEN-318).
- Report: the answer card now separates the unit from the big total ("231.4M tokens", it read "231.4Mtokens"), the window toggles (Last 30 days / All history) no longer wrap to two lines, and the median input size per request is rounded to a whole token count.
- `scripts/demo.py` builds the demo with the clock frozen at the end of its September data, so the report's "last 30 days" sections (Cost facts, Cost per outcome, Next actions) show data instead of "No rated units"; the "generated N ago" chip still reads the real time.
- Second `tokenatlas quota show` now returns the same answer as the first when an automatic budget is cached (TOKEN-308).
- `cloud-ingest`: make operator erase atomic with migration `0003`/`0004` follow-ups (TOKEN-222).
- `quota show --used` without `--resets` now warns, when the trailing window logs more than the budget predicts, that the window is approximate and may span the previous reset, and tells you to rerun with `--resets` (TOKEN-304).
- Add conservative median-centered outlier trimming (`AUTO_TRIM_FACTOR = sqrt(AUTO_MAX_SPREAD)`, `AUTO_TRIM_MIN_POINTS = 6`, `AUTO_TRIM_MIN_KEPT_SHARE = 0.6`) to `budget.derive_auto()` when more than 60% of points form a tight cluster and dropped points do not form `AUTO_MIN_WINDOWS` newer windows, surfacing excluded outliers in `quota show`; prevents isolated cloud-blind lows or reset-skewed highs from disabling Claude auto-budgets while keeping `>= AUTO_MIN_WINDOWS` newer windows protected for real plan changes; bumps `CACHE_VERSION` to `3` (TOKEN-218).
- Add `claude-opus-5-6` and `claude-sonnet-5-6` list prices to `tokenatlas/prices.json` (matching 5.5 rates: `$4/$20/$0.20` and `$2/$10/$0.10` per 1M tokens) so recent Claude Desktop and cloud requests are no longer left unpriced (TOKEN-218).
- Derive automatic Claude calibration points from unanchored `claude-desktop` readings (`resets_at: null`) in `claude-quota.jsonl` when consecutive readings rise monotonically inside one window length without crossing a known reset or split-account window, keeping `quota_share.read_claude()` strict for per-turn attribution (TOKEN-218).
- `tokenatlas refresh` now uses the existing `os.stat()`-based `_present()` helper instead of `Path.exists()` when classifying missing roots, so a `PermissionError` on Python 3.12+/3.14 exits with code `1` rather than being misreported as absent with exit code `3` (TOKEN-303).
- `tokenatlas.cloud_sync._schema()` ignores `sqlite3.OperationalError: duplicate column name` when concurrent processes migrate a pre-revision `dirty` table to add `rev` (TOKEN-222).
- `tokenatlas.cloud_sync._get()` performs a single bounded retry on transient HTTP `502`/`503`/`504` responses, honoring a capped numeric `Retry-After` header (TOKEN-222).

## [1.39.0] - 2026-12-22

### Added

- `tokenatlas quota show --used --harness antigravity [--bucket gemini|third_party]` compares an Antigravity UI reading read-only against observed list price in that bucket's window (and latest `quota_status` meter when present), without storing anything (TOKEN-297).
- `tokenatlas quota show --used --harness codex` now compares against the latest matching vendor meter in logs (`vendor_meter` with `gap_pp`) when no calibrated/automatic budget exists yet, and breaks down unpriced and unknown-plan requests by model (TOKEN-296).
- Automatically import unseen Claude Desktop quota samples (`fh` 5h %, `sd` 7d %) from local `plan-usage-history.json` into `claude-quota.jsonl` during `collect` (symlink-safe, mode `0600`, drops org UUID, deduplicated via `claude-desktop-quota.last`) so Claude readings stay fresh even without statusline hooks (TOKEN-294).
- Show cloud sessions in the report with synthetic demo cloud data (`remote_projects`, `cwd: "cloud:..."`, and seeded `cloud/events.sqlite3`), an `All / Local / Cloud` surface filter and share split in the answer card, and a localized cloud sync status line (`last synced N min ago, K sessions`, zero session IDs in shared reports) (TOKEN-262).
- Add a localized `Report generated {age}` header chip derived from `generated_at` with the full UTC timestamp in `title` (TOKEN-263).

### Changed

- On phone widths (`<= 640px`), collapse the answer card coverage note into a `<details>` disclosure and group the JSON/CSV/Print actions into a single compact `Export` menu while keeping desktop and print layouts intact; use live `matchMedia('(max-width:640px)').matches` checks inside click handlers (TOKEN-264).
- Trim redundant wording in the usage-over-time intro copy without removing semantic caveats (TOKEN-264).

### Fixed

- `tokenatlas usage --window 5h|7d` emits per-bucket (`gemini` / `third_party`) window views for multi-counter Antigravity instead of skipping it with `several counters (accounts) for this harness`, and keeps stale resets labelled `[stale reset ...]` (TOKEN-297).
- `tokenatlas upgrade` now allows the optional `zstandard` dependency (`tokenatlas[zstd]`, used for `.jsonl.zst` Codex rollouts) instead of refusing the environment as containing other applications (TOKEN-274).
- `tokenatlas quota show --used` gap output now mentions a mid-week meter reset alongside an undersized budget when logged cost exceeds what the budget predicts (TOKEN-274).
- `tokenatlas usage` no longer labels local-provider requests (such as `homebox` `qwen4-35b-a3b`) as `unpriced` in harness/model summaries; they now report `N local req (no list price)` (TOKEN-298).
- `tokenatlas usage` marks Antigravity bucket reset timestamps older than the bucket window as `[stale reset ...]` instead of presenting them as current resets (TOKEN-297).
- `tokenatlas quota show --used --harness <h>` filters the displayed budgets to the requested harness so unrelated Claude auto-budget noise is hidden when inspecting Codex (TOKEN-296).
- Cache `tokenatlas quota show` automatic budgets and over-cap counts in `quota-auto-cache.json` keyed by history revision, sidecar change token, manual budget file token, price table, `--keep`, and UTC hour, and load only the requested harness/window for `--used` on cache hits — cutting repeat `quota show --used` from ~2.3 min to <1 s on large histories (TOKEN-295).
- `tokenatlas schedule` on macOS now waits for asynchronous `launchctl bootout` to finish (polling `launchctl print` for up to ~30 s) and retries `launchctl bootstrap` with exponential backoff (both on install and on rollback), warns when stopping a running `collect` (restarted by `RunAtLoad`), and includes a recovery hint on final failure (TOKEN-291).
- `cloud-ingest` now accepts percent-encoded `Bearer%20` (and case-insensitive `bearer`) in the `Authorization` header because Claude Code's OTel exporter sends `OTEL_EXPORTER_OTLP_HEADERS` without percent-decoding; strict token validation is unchanged (TOKEN-290).
- `tokenatlas schedule` now preserves `TOKENATLAS_CLOUD_URL`, `TOKENATLAS_CLOUD_PULL_URL` (`https://` or loopback `http://`), and `TOKENATLAS_CLOUD_READ_TOKEN` (printable ASCII without spaces) in LaunchAgent, systemd, Task Scheduler, and cron environments instead of dropping them via the `is_absolute()` path filter; invalid cloud values warn on stderr and tokens are redacted in `--dry-run` and `--status` output (TOKEN-289).

### Documentation

- Align `README.md` and `docs/energy-constants.md` on the full-stack operational inference boundary (removing the contradictory GPU-only claim), update Oviedo et al. (`arXiv:2509.20241`) figures while noting the *Joule* vs arXiv difference, and add OpenAI (Dec 2026: 0.33 Wh median / 2.9 Wh mean) and Google (Elsworth 2025: `0.24 Wh = 0.14 + 0.06 + 0.02 + 0.02`, PUE `1.09`, `2.4×`) breakdowns (TOKEN-246).
- Document the ChatGPT unified meter / Analytics external boundary in `docs/cloud-sessions.md` (TOKEN-299).

## [1.38.0] - 2026-12-19

### Added

- `tokenatlas collect` runs `sync-cloud` automatically when `TOKENATLAS_CLOUD_URL`/`TOKENATLAS_CLOUD_PULL_URL` and `TOKENATLAS_CLOUD_READ_TOKEN` are set (opt out with `--no-cloud`, force with `--cloud`; unreachable cloud services warn without failing local collection), and `tokenatlas schedule` forwards cloud sync env vars (TOKEN-266).
- `tokenatlas profile project-alias add|remove|show` and `project_aliases` in `usage-profile.json` unify renamed project folders (such as `mariefred-map-analysus` → `mariefred-lidar`) across `usage`, `top`, `report`, and `--project` filters without mutating stored history (TOKEN-269).
- `tokenatlas quota snapshot --harness claude [--5h PCT] [--7d PCT] [--resets-5h ISO] [--resets-7d ISO]` records Claude 5h/7d quota readings into `claude-quota.jsonl` outside interactive CLI statusline sessions (TOKEN-268).

### Fixed

- OpenCode SQLite WAL `changed_during_read` no longer marks `refresh` as `partial` or fails `collect` (`exit=1`), because `collect_opencode` reads an atomic `BEGIN ... COMMIT` snapshot; `changed_during_read` is still counted and `checkpoint` stays `None` so the next `refresh` re-reads new WAL rows (TOKEN-265).
- `prices.json` aliases `google-ai-plan` → `google` (`gemini-4-hydrogen`) and `oaikey` → `openai` (`gpt-6-luna`, `gpt-6-astra`), and registers `homebox` in `local_providers` (`qwen4-35b-a3b`) (TOKEN-270).

## [1.37.0] - 2026-12-18

### Changed

- Report on phones (TOKEN-257): the "Usage over time" chart is drawn at the real screen width (taller, 12.5 px axis labels, no empty gap above it) and is redrawn when the window is resized; the long sections (costliest turns, cost facts, energy, sessions, coverage and the rest) start collapsed behind a header toggle on screens up to 640 px wide, which cuts the demo report's phone scroll from about 27,000 px to about 11,700 px. Linking to a section (`#sessions`) opens it. Desktop and print are unchanged.
- Energy card (TOKEN-258): only the headline figure, the range and the one-line caveat are visible; the split, fallback and factor sources, lower-bound and coverage notes, the full formula and a link to the README methodology moved into a collapsed "How it is computed" disclosure.

## [1.36.0] - 2026-12-14

### Added

- Consistent units and cost shape in `--json` (TOKEN-251), additive, schema versions stay `/1`: money is `cost_usd` (float USD list price, `null` when unknown) next to the older `cost` (float in `usage`/`top`/`activity`, `{"USD": x}` map in `session`/`rate`/`overhead`) (the `penalty_cost_usd` in `cache` is a re-cache penalty, not the cost, and gets no `cost_usd`; overhead `excluded.cost` is a map of exclusion-reason counts and gets none either); energy `*_mwh` (milli-watt-hours, not megawatt-hours) gets a `*_wh` twin in watt-hours (`mid_wh`, `low_wh`, `high_wh`, `parts[].wh`); `doctor.last_snapshot_age` gets `last_snapshot_age_s` and `show.age_seconds` gets `age_s`; `overhead` `fixed_share_of_input.share`, `.median_session_share` and `fixed_cost_share.share` are 0-1 shares next to the 0-100 `pct` / `median_session_pct`. Convention and deprecation list in `docs/agents.md` ("Units and cost shape"). Deprecated, to be removed in a later schema version: `cost` as a money key, `*_mwh` as the preferred energy key (use `*_wh`), `last_snapshot_age`, `age_seconds`, overhead `pct` and `median_session_pct`. Existing values are unchanged.
- Central harness registry (`tokenatlas/harnesses.py`, TOKEN-248) with per-harness capabilities, replacing the hardcoded harness tuples across the CLI, history, limits, overhead, insights, report and resume code. `usage`, `top`, `overhead`, `cache` and `doctor` JSON, and the report data, carry a top-level `capabilities` map (additive; schema versions unchanged). An unsupported capability is `null` / `"n/a"` / `"not_applicable"`, never `false` or `0`.

- `usage` (TOKEN-253): a cost-mix line next to the token-mix bar (share of list price per token class, so "cache read 95% of tokens" is no longer the whole story) and `totals.cost_by_class` in `--json` (`usd`, `shares` 0-1, `complete`; when `complete` is false, because a request is unpriced or incomplete, the shares are shares of the priced part only, not of the whole). Every model row carries `price_status` (`priced`, `free`, `local`, `missing`, `partial`), `price_status_counts` and its own `cost_by_class`; the text shows `free`, `local`, `unpriced` or `unpriced 31/32 req` instead of an ambiguous `≥$0.00`.
- `cache --json` (TOKEN-253): a `by_harness` list (every harness with `cache_model` from the capability registry, `status` `analysed` or `not_applicable`, a `reason`, and its requests and cache tokens in the window); each cause has a human `label` (for example `idle_5m_to_1h` is "idle gap, 5 min to 1 h"). The Claude and Antigravity blocks now share `recache_cost_usd` and per-cause `cost_usd` / `share_of_cost` (the old `penalty_cost_usd` / `share_of_penalty_cost` / `share_of_write_cost` keys stay); Claude also gets `recache_requests`. The text view prints causes by label and a "Cache model by harness" section.

### Changed

- Energy (TOKEN-256): Gemini and GPT requests no longer count at the Opus level. They use each vendor's own published per-prompt figure, converted to a factor relative to the Opus anchor (Google 0.24 Wh median Gemini Apps text prompt, 2025-08-21: factor 0.32; OpenAI 0.34 Wh average ChatGPT query, Altman 2025-06-10: factor 0.45; assumed reference prompt 500 input + 400 output tokens, the factor-3 uncertainty is kept). Other models stay on the fallback factor 1.0. Google's figure is full-stack (includes idle machines, host and datacenter overhead; accelerator-only 0.10 Wh) while the Claude-anchored constants are not, Altman's figure has no stated boundary or methodology, and both describe consumer chat apps applied to every model of the vendor regardless of size. Pi's `openai-codex` provider counts as OpenAI through the credit table's `provider_aliases`; `gpt-oss*` (open weights), the o-series and codex-mini stay on the fallback. The `energy` insight fact gains `factor_sources` (request counts per `tier`, `vendor:<name>:<date>`, `fallback`), `fallback_requests` and `fallback_share` (additive; `unweighted_requests` is kept as an alias of `fallback_requests` but its meaning changed: it now counts only fallback requests, not every request without a Claude tier); the report energy card names the source per request, and all strings say estimate. See README "Vendor-published figures".

- Every usage-style command states its window and timezone (TOKEN-252). `usage` header: `Usage <start> to <end> (<zone>, last 7 days by default)`; `top` prints a first line (so the table header is now line 2) with its range (UTC for dates without an offset), where it sits in the history and the zone its times use (Europe/Stockholm, unchanged); `insights` says `all history (data <first> to <last>) · UTC` and that the token-efficiency window ends at the latest collection or request, not now. Defaults are unchanged (`usage` local time, `top`/`insights` UTC), so no JSON consumer changes behavior; `top --json` and `insights --json` gain `window` fields (`timezone`, `first_event`, `last_event`), `usage --json` `window` gains `timezone`, `default_range`, `first_event`, `last_event`, and `meter_notes[]`.
- An empty range with history elsewhere now says `No data in this range. Last data: <date>; try --start <date>` (`usage`, `top`, `insights`; exit 4, `error.details` carries `first_event`/`last_event`); `usage` with a plan meter still prints its meters plus that line.
- `usage` explains each harness without a meter row (Pi, OpenCode: no vendor meter in local logs, 429 rejections count under limit hits; Antigravity: no continuous vendor meter, a meter row appears after a logged 429 rejection) instead of `no readings yet`, from `harnesses.meter_note`; an expired meter reads `last seen 45% on 2026-09-29 (stale)`. The HTML report's binary Claude/Codex fallback for quota rows is replaced by the harness capabilities.
- The report's cache-spend description no longer says only "(Claude)": it names the Claude 5 min / 1 h cache, Antigravity's implicit cache and that other harnesses have no comparable accounting.

- `top --json` `interrupted` is `null` (not `false`) for Antigravity, whose logs never record a user stop; the interrupted-turns insight wording now says so. `overhead --json` `components_available` is `null` where the harness records no components (Pi, OpenCode) and `false` where it does but none were found; new `components_supported`.
- `top --json` rows carry `inputs`, `activity` (shell, edits, web, subagents; null where the harness cannot be read) and `context_source` (TOKEN-249), matching what the text view shows, which now prints the same activity counts. Without `--keep-text` they are read now from local logs (never stored), for the first 50 rows only, with one transcript parse per file. `title` and `final` are text, so they stay behind `--with-text` as before (`final` needs `--keep-text`). `interrupted` and `stopped_request_at` are null for harnesses that do not log a stop; `plan_source` is `n/a` for Pi and OpenCode and null when no row carries it; `usage` meters only take a manual plan for Claude and Antigravity, in the canonical form `plan set` stores.
- `overhead` text (TOKEN-254): Antigravity components now read "supported, but none found" and name the files looked for (GEMINI.md, AGENTS.md, CLAUDE.md) instead of implying the harness cannot report them; the `floor/call` legend sits above the table; skill rows carry a single provenance word (`exact`/`estimated`/`heuristic`) instead of the self-contradicting "(exact, estimate)"; tools with 0 recorded output characters (for example `edit_file`) are summarised in one line instead of printing `0 chars ~0 tokens` rows.
- Energy estimate (TOKEN-254): wording is now "no vendor publishes the real energy per token"; the insights headline line and the report show the share of requests counted with the default factor (1.0, Opus level), and state that GPT and Gemini are likely overstated. OPEN, needs the owner's decision: per-tier factors for GPT and Gemini do not exist yet and none were invented (see `tokenatlas/energy.py`).

## [1.35.0] - 2026-12-13

### Added

- Multi-harness tool, MCP/plugin, skill, and observed lines-of-code activity (TOKEN-240, TOKEN-241): extracts sanitized `tool_counts`, `plugins` (MCP servers/namespaces), `skills`, and numeric `lines_added`/`lines_removed` (never storing source code, prompts, or tool outputs) across Claude Code, Codex, Antigravity, OpenCode, and Pi. Exposed via `tokenatlas activity [--days N] [--by day|week] [--harness H] [--project P] [--max-turns N] [--json]` (`tokenatlas.activity/1`), `tokenatlas usage --activity`, and the offline HTML report's `#activity-section` (saved-view section id `activity`, opt out with `report --html --no-activity`; a `view.json` saved with the `activity` section requires TokenAtlas 1.35.0 or newer to load, matching `cache-spend`).
- Historical 5-hour and weekly plan quota windows (TOKEN-242): reconstructs distinct 5h (`300m`) and weekly (`10080m`) quota windows across Codex rollouts, Claude statusline/429 records, and Antigravity 429 windows with feature (`main`, `subagents`, `code_review`), surface, token/cache-read, and list-price USD breakdowns. Exposed via `tokenatlas quota history [--days N] [--harness H] [--json]` (`tokenatlas.quota_history/1`), `tokenatlas usage --history`, and side-by-side 5-hour and weekly tables in the HTML report.
- Messages and turns over time plus enriched thread & project attribution (TOKEN-243): `tokenatlas usage --messages` and the HTML report analytics toggle (`Tokens` | `Cost` | `Messages/Turns`, groupable by model, surface, or harness) track user turns, API requests, tokens per turn, and list-price cost per turn; `usage` threads add `model_mix`, `efforts`, `service_tiers`, `surfaces`, and optional `quota_share_5h`/`quota_share_7d`, plus `by_project` per-project thread shares.
- Antigravity quota meters and Gemini vs Third-Party 5h/7d buckets (TOKEN-244): surfaces Antigravity 429 `ResourceExhausted` quota windows in `quota_status` / `usage` alongside Claude and Codex, splits Antigravity 5h/7d activity into Gemini (`google`) vs Third-Party (`anthropic`/`openai`) in `usage` and the HTML report, and prints an explicit notice when recent Claude usage has no active statusline readings (Claude Desktop, Cowork, `claude -p`).


## [1.34.0] - 2026-12-13

### Added

- Full Antigravity support across all surfaces (TOKEN-101): App (`~/.gemini/antigravity`), CLI (`~/.gemini/antigravity-cli`), IDE (`~/.gemini/antigravity-ide`), Web/remote containers, and SDK. Reads protobuf-encoded `conversations/<cid>.db` SQLite databases (read-only: settled WAL databases without a non-empty `-wal` open with `mode=ro&immutable=1`; active WAL databases open with `mode=ro`, or from a private temp copy when no `-shm` exists, so the source directory is never written to), falls back to `brain/<cid>/.system_generated/logs/transcript.jsonl`, enriches project/title/parent metadata from `conversation_summaries.db` and `cache/last_conversations.json`, attributes provider per call across mixed Gemini/Claude conversations, rolls up subagents with concrete swarm role names (`worker:<role>`, TOKEN-238), records 429 `RESOURCE_EXHAUSTED` quota rejections with parsed 5-hour/weekly windows and relative reset times, and supports `ANTIGRAVITY_HOME`, `tokenatlas refresh --harness antigravity`, `top --keep-text`, turn context (including `tool_counts` and turn-scoped `subagent_activity`), `overhead` (untruncated `transcript_full.jsonl` skill sizes, per-tool context attribution, and static `overhead_items`, TOKEN-236/239), `sessions`, `resume` (`agy --conversation <id>`), `usage`, `report` (with per-surface client attribution and Google Gemini 4 / 3.5 list pricing), `view`, `plan set --harness antigravity`, and `schedule`.
- Implicit-caching re-cache analysis for Antigravity/Gemini in `tokenatlas cache` and the HTML report's cache-spend section (TOKEN-235): detects mid-session cache drops (`idle_gap`, `model_switch`, `mid_turn_eviction`) with API-equivalent penalty cost while keeping Claude's TTL what-if intact.
- `reasoning_share` cost fact in `tokenatlas insights` (TOKEN-237): reports observed reasoning tokens as a share of output, API-equivalent reasoning cost, and a breakdown by harness, model, and effort.
- `scripts/antigravity_cloud_digest.py`: zero-dependency stdlib `Stop` / `SessionStart` hook for ephemeral Antigravity Web and remote sessions that incrementally digests transcripts while stripping all prompt, tool, thinking, and assistant text into `<state>/brain/<conversationId>/.system_generated/logs/transcript.jsonl` for `tokenatlas refresh --harness antigravity --root <state>`.
- Packaged `prices.json` updated with Google Gemini 4 / 3.5 list prices (`gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`) and OpenAI `gpt-6.2-sol`, `gpt-6.2-astra`, and `gpt-6.3-astra` standard/long-context/fast list prices.
- `tokenatlas usage --by day|week` (TOKEN-230): the token mix and list price per local day or week, per harness (models in `--json`), with the cache-read share of each bucket so a rising or falling cache share shows. Same honesty rules as the rest of `usage`: unpriced or incomplete requests make a bucket a lower bound (≥), ambiguous-identity requests are in no bucket.
- `tokenatlas plan price set --harness claude|codex USD` / `remove` (TOKEN-231): your monthly plan price, kept locally. When set, `usage` shows per calendar month the list-price value of what tokenatlas saw versus the plan price (multiple, break-even reached or the list-price use still missing), labelled as an API-equivalent estimate and a floor (other devices, chat and cloud may be missing). No provider account data is read.
- `tokenatlas plan credits set --harness codex N` / `remove` (TOKEN-228): a credits balance you read in the app, shown by `usage` with the date you entered it. It is never updated by tokenatlas, since credits are drawn only after the plan's included usage.
- `usage --titles` also shows the lines Claude's Edit, MultiEdit and Write calls wrote and replaced (TOKEN-228), numbers only; other harnesses show none. Codex per-model limits (a separate `limit_id`) are their own meters, covered by a test.

## [1.33.0] - 2026-12-08

### Added

- `tokenatlas usage --titles` (TOKEN-227): each listed thread (also inside `--window` sections) shows its title and what was seen in its largest turns: PR references, `gh pr create` runs, commit subjects and edits, labelled as a sample ("in 15 of the 77 turns"), never as totals or confirmed creations; a thread without a readable local log says so. Read from your local logs through the turn-context reader, only for logs the history recorded as collected on this machine (as `top --keep-text`), one parse per transcript. Printed only: nothing is stored, and cloud sessions (digest without text) have none. Claude's own generated title (`ai-title`) is used when there is no custom title.
- Report (TOKEN-229): the ranking panel can rank by tokens, output tokens or list-price cost (a lower bound with ≥ when a request is unpriced or incomplete), so you can see whether the same project, model or harness leads on every measure. Clicking a row already filters the KPIs and the token-mix bar, which gives the mix per harness or model. A group with no priced request reads "Unpriced" (never $0.00 or 0%), missing output counters stay unknown or a lower bound, each row also shows its share of tokens, and "Group by" / "Rank by" labels name the two tab rows. The cache KPI now says "of input tokens (incl. cache)".
- Report: a token-mix bar under the token KPIs (input, cache write, cache read, output as shares of the selection, sv/en) and the share of tokens on every ranking row (TOKEN-226). It follows the report's filters; no new data is stored.
- `tokenatlas usage` (TOKEN-224, first part of TOKEN-223): one glance with plan meters and reset times (Claude and Codex; stale, expired or missing readings are labelled, never 0% or 100%), the token mix (input, cache write, cache read, output) and tokens, list price and share by harness and model, for `--days` (default 7), `--start/--end`, `--harness`, `--project`. `--json` schema `tokenatlas.usage/1`. Shares are of what tokenatlas saw, not of the vendor's meter. It also lists the threads using the most (`--threads N`, per root session, subagents rolled up, an `unassigned` row so shares add up) and, with `--window 5h|7d`, what ran inside the current vendor window per harness (TOKEN-225); a window without a current reading, or with several accounts' counters, is listed as skipped, never guessed.
- `tokenatlas top` text output labels a turn that rolls up child sessions over a day or more (`spans N days, includes M child requests from K subagents`, TOKEN-220). Accounting is unchanged; `top --json` gains the additive per-prompt fields `rolled_up_requests` and `rolled_up_subagents`.

### Fixed

- `tokenatlas quota show` no longer goes silent after `Read history`: the automatic budgets, the `--used` comparison and the budget cap check each show a progress line with elapsed time.
- Remote sync back-off (Codex and Fable review of #207): state is kept per destination database and bound to the host behind the tag; a host without tokenatlas no longer counts as a successful sync; a `collect` time-limit stop is recorded as a timeout of the active host while a cancellation records nothing; one out-of-range timestamp no longer breaks `doctor` or the report; `backing_off` honours `TOKENATLAS_BACKOFF_MAX`; `TOKENATLAS_FORCE_SYNC` must be exactly `1`; a never-synced host shows `never`; shared reports are no longer rebuilt for host failures they do not show.
- A new forked Codex session is counted on itself, not on its parent (TOKEN-221): a fork rollout also holds a copy of the parent's `session_meta`, which used to win. Forks already recorded in the history stay as they were; see `docs/history-accounting.md`.
- Cache spend: the TTL card states its coverage and qualifies equal amounts, and the section stays visible when only one of the two windows has data (Codex review of #203 and #188).
- `sync-cloud`: truncated reads are detected, publication and the cursor update are atomic, and the time it last caught up is recorded (Codex review of #211 and #213).
- Cloud digest hook: each destination's own queue only, retry state that survives failures, and the same row validation as the receiver (Codex review of #210).
- Cloud ingest Worker (`cloud-ingest/`, not part of the package): review fixes for ingest, retention, erasure and cursors (Codex review of #206, #209 and #212). Upgrading a deployed Worker needs D1 migration `0002_review_fixes.sql` before `wrangler deploy`.
- The multi-day `top` note counts only requests actually rolled up from child sessions and distinct subagent threads: an orphan subagent's own requests are no longer called children, and two subagent files without an agent id count as two (Codex review of #230).

## [1.32.0] - 2026-12-04

### Added

- `tokenatlas quota show --used PCT [--harness --window --resets --at --plan]` (TOKEN-218): compares the percentage the vendor shows now with the list price logged in that window and the budget in use, and prints the part that is not in the logs as a range over the budget's spread. Read-only; nothing is stored and shares do not change. `--json` adds `gap`.
- `doctor` warns (`claude_quota.silence`, with `last_claude_request`, `claude_requests_after_last_snapshot`, `claude_entrypoints_after_last_snapshot`) when Claude requests are logged more than 2 days after the newest quota snapshot: the statusline does not run in the desktop app, cloud sessions or `claude -p`.
- Automatic budgets carry `stale` and `age_windows` (informational; the budget is still used when its evidence is consistent) and `quota show` prints `STALE`.

### Changed

- The quota wording now covers both directions of hidden usage: it makes a calibrated budget too small, and in the current window it makes the logged turns' shares add up to less than the vendor's meter (docs, `quota show`, report).

## [1.31.0] - 2026-11-28

### Added

- Report: the headline total, list-price cost and the four token cards carry a label badge (logged, derived, lower bound or unknown), computed from the same completeness flags as their `≥` and `n/a` display (TOKEN-28).

### Fixed

- Cache spend has its own period buttons, so it keeps a period control when Cost facts is hidden from the view (TOKEN-217).
- Cache spend: when no request in scope has a complete price, costs are `null` (`n/a`) instead of `$0.00` (TOKEN-214).
- Cache spend in a filtered or shared report: a re-cache whose previous request is outside the selection gets the cause `unknown` and no pause length, and the TTL what-if ignores out-of-scope requests, so the report no longer reveals when an excluded request happened (TOKEN-215).
- `tokenatlas cache --json` no longer includes the full session id in `resume_tax`; only the 8-character prefix, as the README says (TOKEN-216).
- `tokenatlas view hide cache-spend` now sticks; a saved layout without the section was read as an old default and the section came back. A view hidden on an earlier version must be hidden once more.

## [1.30.0] - 2026-11-22

### Fixed

- OpenCode: a database with `session_message` but no `session_v2` (or `message` without `session`) is read instead of reported as a schema error (TOKEN-205, TOKEN-199). Session metadata comes from whichever session table exists; with none, the messages import with parent, directory and version unknown and count in `orphan_rows`. Existing OpenCode files are re-read once; a missing required column is still a schema error. Unverified against the real m5/Pi databases (not reachable from the cloud session): if they still report a schema error, `doctor` now names the missing columns.

### Added

- Report: event timeline (TOKEN-179). A bounded, newest-first list of quota stops (the existing limit hits) and of requests without a price or with incomplete counters, grouped per day, harness and model rather than one event per request. Active date and harness filters apply. A blank day is never an event; import diagnostics have no trustworthy timestamp and are listed separately as undated. Limit hits link to the limit-hit section, or say "unlinked" when their turn is not in the report. Not included: timestamped import errors (the import status carries no timestamps) and per-event deep links to turns.

- Report: calendar months (TOKEN-178). A new section compares a chosen month (`YYYY-MM`, in the report's time zone) with the previous calendar month: requests, turns, tokens by class, list-price cost, energy estimate and the covered span. The current month is marked partial, an empty month is unknown (not zero), and unpriced or incomplete data shows as a floor (`≥`). Other filters stay active. "Monthly CSV" exports one row per compared month with period, time zone, filters and coverage fields; the raw CSV export is unchanged.

- Number labels, remaining JSON commands and report legend (TOKEN-28): `session`, `report`, `cache`, `insights` and `overhead` with `--json` carry a `labels` block, and the report's data-coverage section explains the five labels. Per-number markers inside the report are not included.

- Number labels in JSON output (TOKEN-28, first slice): `top --json` carries a `labels` map with the default label of every numeric field (`logged`, `derived`, `estimate`, `lower_bound`, `unknown`) and a sparse per-row override for an unknown or incomplete cost or credits, token counts that are a floor, and a quota share that is observed or only a lower bound. Only keys are added; no number changes. See the README, "Number labels". `session --json` and `report --json` are labelled the same way (inferred links are estimates, incomplete aggregates are lower bounds); `cache`, `insights` and `overhead` are labelled too (facts follow their `provenance`, cache costs with unpriced requests are lower bounds, overhead figures are estimates); the HTML report follows.
- Accounting conformance tests (TOKEN-29): `test_conformance.py` pins 26 cases from the AgentMeasure audit and our own retry, subagent and migration cases (per-block re-summation, replayed Codex `token_count`, resume and fork duplicates, cache and reasoning subsets) against the Claude, Codex, OpenCode and Pi importers; `docs/accounting-conformance.md` lists each as covered, not applicable or a known deviation. One known deviation is recorded (a Codex fork under a new session id, unverified). No number changed.
- The report shows coverage beside the cost and the energy figure (TOKEN-177): how many requests of the current selection have a price (cost) or a model weighting (energy) and complete token counters, the top harness/model groups behind the gaps, a note on requests left out for an uncertain identity, and a link to the coverage section. An empty selection says unknown, not zero usage. Swedish and English; shared reports show counts and model names only. Not yet covered: missing source files and import diagnostics as a reason, and days without observations inside a non-empty range. Formulas and numbers are unchanged.
- Cloud sessions that end on a prompt or a `tool_use` row with nothing after it are flagged (TOKEN-212): interrupted, still running or a lost tail; the rows cannot tell which. The count shows in the report's coverage section and the ids in `doctor --json` (`cloud.incomplete_sessions`).
- `tokenatlas sync-cloud` (and `refresh --all --cloud`) pulls cloud-session usage from the ingest service (TOKEN-210): a local event table keyed by `dedupe_key` committed with the cursor, a rebuilt `cloud` Claude root imported by the normal refresh, a re-pull on `410`, local validation of everything received, and a cloud freshness line in the report's coverage section. See `docs/cloud-sessions.md`.
- The cloud digest hook sends to the ingest service (TOKEN-209): per-line receipts decide what leaves the queue, rejected rows are quarantined, 413/429/5xx/401/426 are handled with back-off or a warning, workflow subagent transcripts are shipped, and `SessionStart`/`SessionEnd` flush queues that other sessions left behind. See `docs/cloud-sessions.md`.
- Remote sync backs off a failing host (TOKEN-198): after 3 failed syncs in a row (`TOKENATLAS_BACKOFF_AFTER`, 0 disables) `remote_sync.sh` skips the host for an hour, doubling per further failure up to 12 hours (`TOKENATLAS_BACKOFF_BASE`, `TOKENATLAS_BACKOFF_MAX`); `TOKENATLAS_FORCE_SYNC=1` tries it now. `tokenatlas doctor` lists each host's failures, last success and next attempt (`remote_sync`), and the report's coverage section flags a host whose syncs keep failing.

## [1.29.0] - 2026-11-21

### Added

- `tokenatlas cache` explains cache spend (TOKEN-27): full re-caches by cause (cold start, idle gap, model, effort or speed switch), the resume tax per session and a 5-minute versus 1-hour TTL what-if, as list-price estimates for Claude requests (`--json` schema `tokenatlas.cache/1`).
- The HTML report has a Cache spend section (saved-view id `cache-spend`, TOKEN-27): cache-write cost and share, re-caches by cause, the resume-tax ranking and the TTL what-if for the last 30 days or all history, following the Cost facts window. Redacted reports show pseudonymized session names only
- `scripts/cloud_digest.py` and `docs/cloud-sessions.md`: a proof of concept for shipping a text-free usage digest out of Claude Code cloud containers from a `Stop` hook (TOKEN-201). Nothing imports the digest yet.

## [1.28.1] - 2026-11-18

### Fixed

- `collect` (and `top`/`report`) are about 3x faster on a 700k-request history: quota shares were computed in quadratic time and are now near-linear with an identical result (TOKEN-189). The 90 s goal is still open; see docs/performance.md.
- Saved report views now cover the answer panel, the subscriptions view and the environment block as sections (`answer`, `subscriptions`, `environment`; a view saved with 1.28.0 lists no such sections, so run `tokenatlas view show answer subscriptions environment` to bring them back), so `view set --sections ''` and `view preset minimal` hide them. Answer-panel turn and project links only appear when their target is in the page (TOKEN-202).
- `quota show` opens the history database through the same read-only path as `report` and `top` (no schema migration and no write transaction; in normal operation it takes only shared reader locks), so it finishes while `collect` is writing. Like those commands it can still recover a hot journal left by a killed writer (TOKEN-203).

## [1.28.0] - 2026-11-17

### Added

- Agent-facing `--json` receipts across reporting/configuration commands, including doctor, refresh, report, collect, rate, snapshot, import, open/show and upgrade. CLI JSON has a versioned `tokenatlas.<command>/1` schema. Existing `top` and `insights` field names are retained and documented in `docs/agents.md`; renaming/removing these fields requires a schema-version change and a breaking-change entry here.
- Actionable examples and option/default descriptions in command help, linked agent documentation, and a reproducible ten-task synthetic CLI smoke/evaluation harness (independent model evaluation still required).
- Headless `open --no-browser`, `show --print-path` and `TOKENATLAS_NO_BROWSER=1`; JSON mode returns a path receipt instead of a bare path.
- Saved report layouts and opening filters: `tokenatlas view` stores section order, presets (`subscription`, `api-cost`, `minimal`, `full`) and opening filters in a versioned local `view.json`; `report`, `open` and scheduled `collect` apply it, shared reports drop private defaults, and "Show everything and clear filters" restores the full report (TOKEN-120).

### Changed

- **Breaking (CLI contract):** commands now exit with 1 internal, 2 usage, 3 not found, 4 no data (and 75 for a locked database). `refresh` exits 3 when every requested source root is absent and 1 for other source problems or partial imports (it exited 2 before); an empty filtered `report`, `top` or `insights` exits 4; `collect` logs go to stderr so `--json` output stays clean. `--json` errors are one JSON object on stderr (`error.code`: `internal`, `usage`, `not_found`, `no_data`, `locked`).

## [1.27.0] - 2026-11-17

### Changed

- The report is shorter and answers first (TOKEN-188): the top shows tokens and cost by tool and by project, the three costliest turns and the share without a price; long lists show the ten largest with "show all"; there is one total with one note on what is incomplete; quota readings older than a day move below the fold and are marked stale; details sit in collapsed sections. Requests are merged per turn and local minute in the embedded data (the page expands them again; every chart grain stays exact), which takes a synthetic 700,000-request history from about 30 MB to about 10 MB.
- Projects are resolved to their git repository (TOKEN-187): worktrees and subdirectories roll up to the repository with the branch or worktree as second level, Cowork `outputs`, `agent-<id>` and short scratch directories are grouped as Cowork, Subagents and Other, and the same repository on another machine or path is one project (matched by its git remote). `--project` accepts a project label, a repository or a saved directory. `insights` lists projects (pseudonyms unless `--private`).
- `collect` loads the history once for `top` and `report` and prices each request once (TOKEN-189, partial): top + report on 700,000 requests takes about 145 s instead of about 176 s in the test container. The 90 s goal is not met yet; see docs/performance.md.

## [1.26.2] - 2026-11-16

### Fixed

- History refresh rereads a file that changed less than 2 seconds before it was read, so a same-size rewrite inside one filesystem timestamp tick is no longer skipped as unchanged (TOKEN-173).
- `overhead` loads the history records of the selected sessions only (none when nothing is selected) instead of the whole history, and shows progress while it works (TOKEN-196).
- Flaky CI tests: the remote sync scp stubs matched a host name inside random temp paths, and the native Windows shell tests had a 10 s deadline for three cold process starts (TOKEN-195).
- Remote sync names an expired Tailscale SSH check ("Tailscale SSH check needs re-authentication (run ssh <host> interactively)") instead of a bare `ssh exit 255`; the login URL is never logged (TOKEN-197).

## [1.26.1] - 2026-11-15

### Changed

- `top` and `report` are faster on large histories (TOKEN-189, partial): on about 700,000 requests a changed `collect` run takes about 61 s for `top` and 103 s for `report`, down from 75 s and 135 s. The history loads with fewer allocations, limit and budget windows use a time index instead of a full scan per window, timestamps are parsed once, and the cyclic garbage collector is paused while a command runs (peak memory about 8 % higher). The embedded report payload uses gzip level 6, so its bytes differ while the decoded data is the same (#191).
- `collect` logs the history size (`requests=`) beside each step's timing (#191).

## [1.26.0] - 2026-11-14

### Added

- Optional `tokenatlas[zstd]` extra (`zstandard`) for reading compressed Codex rollouts; the `zstd` binary on PATH works as a fallback (#185).

### Changed

- List-price coverage is shown beside every cost total: the headline figures, the usage and work panels, and the model-share, price-comparison and interrupted-turn insights report the share of requests without a complete USD list price and the largest unpriced models, following the report filters. `doctor` counts only requests with no list price and warns separately about price entries older than 30 days. `codex-auto-review` is listed as explicitly unpriced (#189).
- Price table re-verified on 2026-11-14: current Claude list prices, `inference_geo=us` multipliers, Ultrafast tiers with their own long-context prices for `gpt-6.1-sol` and `gpt-6-astra`, per-model OpenRouter endpoint sources and OpenCode Zen free models at $0 (#189).

### Fixed

- `overhead` explains an empty result with a `reason_code` (`no_rows_stored`, `filter_excludes_all`, `rescan_found_nothing`, `root_missing`) and says when `overhead --refresh` is needed; overhead data is still collected only by that rescan (#184).
- OpenCode v2 session storage is imported alongside the legacy layout with stable keys; legacy rows win for shared message ids, v2-only messages are linked to their turn by sequence, and a stale-parser check looks at the source data (#186).
- Codex rollouts compressed to `rollout-*.jsonl.zst` and the `~/.codex/archived_sessions` root are imported with the same parser and keys as plain rollouts. Reading compressed files needs the optional `tokenatlas[zstd]` extra (`pip install 'tokenatlas[zstd]'`, `pipx inject tokenatlas zstandard` or `uv tool install 'tokenatlas[zstd]'`) or the `zstd` binary on PATH. Without either, one diagnostic and a count of unreadable files are reported and `doctor` and the coverage section show the import as partial. Rollout files with an unrecognised suffix count as unreadable too.
- Concurrent commands no longer fail with `usage: database is locked` (TOKEN-190). The history uses WAL mode, so long analytics commands and `refresh`/`collect` run side by side. Analytics commands (`report`, `insights`, `top` without `--keep-text`, `overhead`, `session`, `doctor`, `quota show`) are read-only and no longer migrate the schema: after an upgrade run `tokenatlas refresh` once. A lock between writers exits 75 with a `database:` prefix, and `collect` retries and logs the steps it skips.

## [1.25.0] - 2026-10-25

### Added

- Berget's provider-reported per-request CO₂e and IT-energy estimates flow from retained Pi responses or exact-match Pi/OpenCode imports into history, CLI summaries and private/shared reports. Coverage stays explicit, and these estimates remain separate from TokenAtlas's token-based energy proxy (#180).
- An explicit-input Python port of Berget's published emissions calculator, with a separate component breakdown and methodology notes (#180).

### Changed

- The subscriptions view highlights the latest saved Codex reading and keeps older or other readings in a collapsed section with dates. Equally recent scopes remain visible; separate readings do not establish separate accounts (#168).

- **Breaking error-contract change:** missing entities now exit 3 and empty analytics selections exit 4, instead of usage exit 2. Partial refreshes and browser/runtime failures exit 1. JSON errors use an `ok: false` envelope on stderr, with code, message and hint (and optional diagnostic details). Collection diagnostics move from stdout to stderr in human mode; JSON mode includes them in the receipt/error details. Existing JSON results gain an additive schema key.
- CLI ISO date/time inputs now explain accepted formats and accept date-only/local timestamps using the documented command timezone.

### Fixed

- Prompt excerpts in the costliest-turns dashboard are easier to read: larger high-contrast text, a clear label, and wrapping without horizontal scrolling. Turn metadata adapts to the available width; shared reports continue to omit prompt text.

## [1.21.0] - 2026-10-10

### Added

- Deterministic token-efficiency facts in the offline dashboard and the additive `token_efficiency` section of `insights --json`: work-turn concentration, context volume, delegation and equal-window changes. Facts include formulas, coverage and bounded pseudonymous contributors; automatic review and unlinked usage remain separate (#157).
- Explicit input-reduction scenarios with user-selected populations and percentages, labeled as hypothetical arithmetic rather than predicted savings. No model calls, automatic workflow changes or extra transcript capture.

## [1.19.0] - 2026-10-08

### Added

- Local inference in the offline report can be compared with a cloud model chosen by the reader. The hypothetical USD list price uses the same recorded input/output counts, standard rates, no cloud cache reuse, and each model's long-context threshold. The comparison follows filters and shows coverage, price date and unknown local operating cost; it does not claim equivalent quality or actual savings.

### Fixed

- Local usage recognizes providers from the active price table, including `m5` and `inference-gille`, as well as the known and manually configured local providers.

## [1.18.0] - 2026-10-08

### Added

- `tokenatlas schedule` explicitly opts into periodic collection, with macOS LaunchAgents, Linux user timers or cron, and Windows Task Scheduler. `--dry-run`, `--status`, and `--remove` preview, inspect, and manage only TokenAtlas-owned jobs. The scheduled command keeps the selected history database, installation, and configured harness locations (#55).
- Private reports group spending by project and known branch, with the costliest turns and their already-retained prompt text. Unknown branches and requests without a turn remain explicit. Shared reports omit this work context (#79).
- Reports summarize the clients, observed Codex plans, and local inference used in the selected period. `plan set --harness claude` supplies an explicitly manual Claude plan; `profile provider add` recognizes custom local providers. Unknown clients/plans stay unknown, and shared reports do not expose custom provider names (#146).

### Changed

- Reuse history and derived calculations during analysis; skip retained-text and report work when the relevant inputs have not changed. Price, history, retention and profile changes invalidate the appropriate cached work (#143, #56).

## [1.17.0] - 2026-10-05

### Fixed

- Coverage summary (#151): file and line-diagnostic totals per harness come from the history's distinct locally collected files (`doctor` adds `files_by_harness`, counts only), so roots refreshed both as a folder and as one of its subfolders no longer count a file twice. Read errors still add up per scan.

### Changed

- Report clarity (#145): "At a glance" is a bulleted list with the key numbers in bold. A collapsed glossary ("Ordlista"/"Glossary") explains turn, request, request without a turn, list price (with the price table's date), interrupted turn and the limit-share range, and the terms in the glance list carry the same text as tooltips. Limit-share ranges read "The costliest turn is credited with at least 8%, at most 38% of the weekly Codex limit – 603 other turns ran at the same time …" instead of "8–38% (shared with 603 turns)", and the glossary, tooltips and summary say that the account meter also counts usage the logs do not see, so a real share can be below the lower bound; a range with no upper bound is explained by the missing final reading. The token cards show the unit, and the prompts section says the text is shown because the report is private (a shared report never carries it).
- Section 6 (coverage) shows one line per harness, e.g. "204 source folders · 907 files · all ok · 0 source diagnostics", lists individually only roots that are not ok or have diagnostics, keeps the full list collapsed, and explains "source diagnostics" (#147).

### Added

- A "Back to top" button in the report (#148).

## [1.16.0] - 2026-10-05

### Added

- Progress on stderr for slow commands (#142): `open`, `refresh`, `report`, `top`, `insights`, `quota show`, `session`, `rate`, `overhead --refresh`, `import`, `snapshot` and `collect` show a live line (spinner, step, file count, elapsed seconds) in a terminal and keep a `✓ step (time)` line per finished step. Not a terminal: silent; `TOKENATLAS_PROGRESS=1` gives plain lines, `=0` turns it off. stdout is never written, so results are unchanged; `collect`'s log lines are as before.

## [1.15.0] - 2026-10-05

### Security

- Opt-in turn context (#134): the local `git log` for commit subjects no longer starts programs named by a project's repository-local git config. Signature verification (`log.showSignature` with `gpg.program`, `gpg.ssh.program`, `gpg.x509.program`), pager, external diff, alternate-refs command, ssh command, hooks and transports such as `ext::` are neutralised with fixed `-c` overrides, and the git environment is an allowlist with `GIT_ALLOW_PROTOCOL` empty (which repository config cannot override), `GIT_CONFIG_NOSYSTEM`, no lazy fetch and no inherited `GIT_*` variables. Commit subjects and time filtering are unchanged.
- Remote sync no longer prints SSH, SCP or import diagnostics raw (#135). A compromised configured peer could put terminal control sequences (clear screen, clipboard writes, BEL, carriage-return overwrites, C1 controls) in an error message. `remote_sync.sh` now shows control bytes as visible `\xNN` escapes (tab and newlines are kept; non-ASCII bytes in these remote messages are escaped too, so they appear as `\xNN`), and the Python side applies the same escaping (`terminal_safe`) to import and collect error text, keeping UTF-8 readable. Host validation, timeouts, cleanup and continuing with the other hosts are unchanged.
- Shared (redacted) reports now show a model name only when it is an exact, known public identifier: listed (as the model or one of its aliases, for that provider) in the packaged price table or ChatGPT credit card. Any other name, including a private suffix under a recognised family such as `claude-sonnet-4-6-acme-internal`, is replaced by a stable pseudonym ("model 001") everywhere: rows, filters, top lists, and the insight facts (model share, price comparison, credits and its unrated-model list). Before, a broad family-prefix pattern (`claude…`, `gpt…`, `gemini…` and so on) treated such names as public. Private reports are unchanged. Reports cached under the old policy are rebuilt: the redaction revision is part of every report's identity, so `open` and `report --if-changed`/`--max-age` never reuse them (#133).
- Opt-in prompt text and turn context capture (`--keep-text`) now reads only locally collected sources (#132). Imported source references (`<machine>:<path>`) and relative paths never reach the local readers, whatever machine id the observation claims; the prompt store, the prompt reader and the context reader each check provenance (absolute, not imported, existing regular file). `import` now rejects a snapshot that contains triggers or views, opens it read-only for the check, and rejects one whose machine id is not the `m-<32 hex>` form tokenatlas generates (a forged id such as `C` could turn an imported path into a Windows drive path), and a source with a `:` before its first separator is only local as a real drive path on Windows. Capture needs positive evidence of local collection: files recorded by a local refresh carry `origin='local'` (an additive column), imports never do, and existing databases are upgraded conservatively (only rows a local refresh checkpointed stay eligible; the rest becomes eligible again when a local refresh sees the file). Mesh imports, merging and deduplication are unchanged: imported observations still appear in reports, they just never get local text or context.

### Changed

- Limit shares: a turn that overlapped others now shows a **range**, not a cost-weighted point (#131). The lower bound is the counter movement while the turn was the only active participant, the upper bound all the movement while it was active, so any true split lies between them. Observed turns keep `~3%`; a shared turn reads "2–28% of the weekly Codex limit (shared with 4 turns)" (sv "2–28 % av veckogränsen för Codex (delad med 4 turer)"), "< 1%–28%" when the lower bound is 0; a range of at most 5 points also shows a point, "≈ 9% (7–11%)". Unpriced participants no longer make a share unknown (the bounds need no prices); only resets, real counter drops and a missing reading before the first request do. `top` and `--json` add `lower_percent`, `upper_percent` and `shared_with` (`delta_percent` stays for observed and narrow cases); cards, phone cards, "At a glance" and the insights fact show the ranges. Calibration (manual and automatic) applies only where there is neither an observed share nor a range. `docs/quota.md` explains the bounds.

## [1.14.1] - 2026-10-04

### Fixed

- Quota budget: an automatic budget (#116) is now used for shares only with enough consistent evidence: at least 3 points from at least 2 distinct windows, the largest at most 4 times the smallest. A single limit hit (for example "≈ $0.65 per 5 hours") no longer turns a normal turn into several hundred percent. A budget without enough evidence is still listed by `quota show` (and `--json`: `used`, `not_used`) with the reason ("not enough evidence yet (1 of 3 points)", "points disagree too much (spread ×5.0)"). An automatic share above 100% of a window is shown as unknown ("share unknown: the automatic estimate does not fit this turn"), never as a number, and `quota show` counts those turns. The share text now names the evidence: "≈ 4% of the weekly Claude limit (estimated from 5 limit hits)", "12 statusline readings" or both (sv equivalents). Manual calibration is unchanged.

## [1.14.0] - 2026-10-04 (not published to PyPI; superseded by 1.14.1)

### Changed

- Claude: `tokenatlas statusline` now records quota snapshots by default (#117, #92). If your Claude Code statusline runs `tokenatlas statusline`, recording starts with its next run after you upgrade. Each snapshot is a timestamp, the session id and the 5-hour and weekly percentages and reset times that Claude Code already shows in its statusline, appended to `claude-quota.jsonl` (0600) next to the history database; it stays local and nothing is sent. Turn it off with `--no-record-quota` on the statusline command or `TOKENATLAS_NO_QUOTA=1`; to remove what was recorded, turn recording off first, then delete `claude-quota.jsonl` and `claude-quota.last` (and `claude-quota.lock` if present) next to the history database. `--record-quota` is still accepted and does nothing; `statusline --setup` prints the command without a flag and documents the opt-out. `doctor` now reports recording as active when the statusline is tokenatlas's and not opted out, and warns when the statusline is not tokenatlas's (no snapshots possible) or recording is disabled. The #92 guarantees are unchanged: 0600, no symlinks, a non-blocking lock, and a failure never affects the status line.

### Fixed

- Report: a turn's share of the weekly or 5-hour limit belongs to the whole turn, so when a filter or zoom selects only part of its requests the card and the "At a glance" sentence now say "(whole turn)" / "(hela turen)" instead of presenting it as the selection's share; the payload gains `prompt_requests` (each card turn's total request count). The Limit hits and Limit windows sections now state that they ignore the filters (the hits included when the report was built; the most recent windows of each limit) (#125).
- Shared reports: the `context_size` insight fact no longer names an imported harness verbatim; it uses the `limit_hits` allowlist (claude, codex, pi, opencode, else "other") in values and text (#108).
- Report: quota shares name the limit the same way everywhere (cards, `top`, insights, "At a glance"): "weekly Codex limit", "5-hour Claude limit" (sv "veckogränsen för Codex", "5-timmarsgränsen för Claude") (#115).
- Tests: `CollectSignalWindowTest` no longer flakes on macOS CI when signalling a process group whose leader has exited (`PermissionError`); `_stop_group` already treated it like `ProcessLookupError`, now covered by a unit test (#113).
- Report: limit windows on phones: the "Limit windows" table becomes one small card per window at 640 px and below instead of clipping the Resets column.
### Added

- Quota budget: automatic calibration from your own history (#116). Without any `quota calibrate` reading, tokenatlas derives budgets at `report`, `top` and `quota show` time (nothing is stored) from Claude limit hits (the list price seen in the hit's window is "100% = $X") and from Claude statusline readings (the cost between readings that rose by at least 5 percentage points over that rise; windows with under $0.50 or an unpriced request are skipped and counted). The budget per harness and window is the median of the last 8 windows' points, with count and spread; Codex `window_full` hits are the fallback. Manual readings and `quota set` always win. Turns with no observed, estimated or manually calibrated share get `label: "auto-calibrated"` (`≈ 4% of the weekly Claude limit (estimated from your limit hits)`; whole percent, `≥` for a floor), so old Claude history has shares. `quota show` (and `--json`, key `automatic`) lists the automatic budgets separately with source, point count, spread and date range. Usage the logs do not see makes the budget too small and shares too large. Private reports only; shared reports carry no automatic shares or budgets.

## [1.13.0] - 2026-10-04

### Added

- Claude: opt-in quota snapshots give turns a share of the 5-hour and weekly limit (#92). `tokenatlas statusline --record-quota` (also `--setup --record-quota`) appends the quota readings of Claude Code's statusline payload to `claude-quota.jsonl` (0600) next to the history when a value changed, pruned to the last 60 days above 5 MB; the default stays read-only and a write failure never changes the status line. `report`, `open`, `top` and `insights` join the readings to Claude turns like Codex ones (`~6% of 5-hour Claude limit`), and `doctor` reports whether recording is on. Snapshots exist only while a Claude Code UI session is open; `claude -p`, SDK runs and chat are not recorded, and the values are account-wide. The limit windows table is now titled "Limit windows".
- Report: an "At a glance" ("I korthet") summary above the KPIs (#78). Two to six sentences computed in the page from the same rows as the cards, so they follow the filters: period, turns and requests, cost at list price (`≥` when a request is unpriced or incomplete), the share of the ten costliest turns, the costliest day, limit hits in the selection, interrupted turns, and the costliest turn's share of its weekly or 5-hour limit when known. No advice, no model call; shared reports add no names or text.
- Quota budget (#93): `tokenatlas quota calibrate | set | show | forget` turns list price into a share of your limit. Copy the used percentage from `/usage` (Claude Code) or the Codex limits display with `quota calibrate --harness claude --window 7d --used 52% --resets "2026-10-09 21:00"`, or state a size you know with `quota set --harness claude --window 7d --budget-usd 900`. A reading is stored with the list price tokenatlas saw for that harness's own provider in the window (Claude: reset minus the window length, or the trailing window marked approximate without `--resets`; Codex: always the trailing window, and only requests on one plan count: readings and budgets are kept per plan, `--plan` names it, default the plan seen in the window, an error when several were active); the budget is the median of cost seen / used over your readings, shown with the min-max spread and the number of readings, and readings older than 8 windows are ignored (`--keep`). A manual budget wins. Turns that have no observed or estimated share (Claude, whose logs carry no percentage) then show `≈ 4% of your weekly Claude limit (your calibration, 2026-10-03)` in `top` and `top --json` (`quota_share.label` `calibrated`, with a `calibration` object) and on the report's turn cards, and the report lists the derived budgets under "Your calibration". A turn with unpriced, incomplete or ambiguous requests shows a floor (`≥ 3%`) or "unknown", never `< 1%`. A calibration is rough: list price per percent varies 2-3x between weeks, a changed model mix drifts it, and usage tokenatlas does not see (chat, other machines, cloud tasks) makes the budget too small and shares too large. Readings are kept in `quota-budget.json` next to the history (0600) and are repriced from the history when another price table is used; nothing leaves the machine. Shared reports carry no calibrated shares and no budgets. Without a calibration nothing changes.

## [1.12.0] - 2026-10-03

### Added

- Codex: the history keeps the plan quota from each `token_count` event on the usage observation (#89), as a new `quota` field: plan and limit id, a reached-limit type if any, and per window (5-hour or weekly) the used percentage, window length and reset time. Nothing visible changes yet; later features can use it to show a turn's share of the limit. The credit balance and other account state are not stored. Existing Codex histories are re-read once.
- Interrupted turns (#96): the collectors record when the user stopped a request, as the harness logged it (Claude Code `[Request interrupted by user` rows, Codex `turn_aborted`, Pi `stopReason: "aborted"`, OpenCode `MessageAbortedError`) in a new observation field `flags` (`["interrupted"]`, additive column within schema 2). A turn with a flagged request is `interrupted` (with `stopped_request_at`, the time of the observation that carries the flag: the request running when the user stopped, or, when the stop message itself has no usage (OpenCode, Pi), the latest earlier request of the same turn) in `tokenatlas top` (text ` · interrupted`, and `--json`), gets an "Interrupted" / "Avbruten" badge on the costliest turns in the report, and an `interrupted_turns` cost fact (number of turns, their list-price cost and share of priced cost; unpriced turns are counted, never guessed) in `tokenatlas insights` and the report. It is a label, not a verdict: an interrupt can be a correct early stop. Existing Claude, Codex, Pi and OpenCode histories are re-read once.
- Limit hits (#91): a rejected Claude request (`quotaLimits.status: rejected`) and a Codex observation that reports a reached limit now name a hit: the report gets a "Limit hits" section (hidden when there are none) with the turn that hit the 5-hour or weekly limit, when it resets, and the three turns that used the most list-price cost in the window as a share of what tokenatlas saw in it. The turn card gets a badge, `tokenatlas top --json` a `limit_hit` key, and the cost facts a `limit_hits` count. Retries of one rejection count as one hit. Usage on claude.ai, ChatGPT or other machines counts toward the same limit but is not in the logs. Rejected requests carry no tokens, so they are kept in the history as limit events but never counted as requests, costs or energy. Existing Claude histories are re-read once.
- Codex: share of the weekly or 5-hour limit per turn and per window (#90), and the quota research behind it (#94, `docs/quota.md`). `top` and its `--json` (`quota_share`), the report's costliest turns (also on phone cards) and a new "Codex limit windows" table (recent windows with peak percent, whether the limit was hit, and the list-price cost tokenatlas saw in them), and an `insights` fact for the three costliest turns show the observed share (`~3%`, `< 1%`), or an estimate (`≈`) when concurrent turns shared the movement. Shared reports keep the percentages. The demo gets synthetic weekly quota snapshots.

## [1.11.0] - 2026-10-02

### Added

- Back to the conversation from a costliest turn (#84). A private report shows the turn's resume command (and `tokenatlas top` prints it under each turn), `cd <cwd> && claude --resume <id>` / `codex resume <id>` / `pi --session <id>` / `opencode --session <id>`, quoted in Python, with a Copy button; Codex turns also get an "Open in Codex" link (`codex://threads/<id>`, UUID ids only), and each turn has a "Copy prompt" button and its time. The link and commands open the whole conversation, not the turn: scroll or search to it. Claude Code has no deep link, so only the command; it needs a known directory. Shared reports carry no ids, commands, links or paths. In demo reports (`demo: true`, set by `scripts/demo.py`) "Open in Codex" and the command's Copy button explain in a small toast instead of opening or copying. The `top` table's old raw `resume` column is replaced by that validated, quoted command line; ids that contain `:` no longer collide in the report payload.
- ChatGPT credit equivalents for OpenAI/Codex usage (#83): a versioned rate card (`credits.json`, source and retrieval date 2026-10-02), a `credits` cost fact in `tokenatlas insights` and the report, and `≈ N credits` next to the cost of each costliest turn (also in `tokenatlas top`), in Swedish and English. It is what the usage corresponds to, not what was drawn; fast mode counts at 2x, other speeds, unknown models, requests with cache writes and unknown token counts are left out and counted.

### Fixed

- Codex: the collector reads `service_tier` from `thread_settings_applied` events. The latest setting applies to every later request in the rollout: `priority` or `fast` is priced with the Fast modifier, `flex` with the Flex modifier, and `default` as explicit standard without the "not recorded" assumption. Requests before any setting, and after a setting without a tier, stay unrecorded; an unknown tier is kept and left unpriced rather than guessed. Existing Codex histories are re-read once (#86).

## [1.10.1] - 2026-10-02

### Changed

- Report: on narrow screens (640 px or less) the costliest turns show as cards. Each card has rank and cost first, then harness, project and time, the labelled figures and the full prompt text, so cost and prompt are visible on a phone without scrolling sideways. The desktop table is unchanged (#80).
- Demo (`scripts/demo.py`): the ten costliest turns span Claude Code, Codex, Pi and OpenCode, not only Claude. `demo-summary.json` lists the top 10 with the same ranking as `tokenatlas top` (#81).

## [1.10.0] - 2026-10-02

### Changed

- Report: the costliest turns come right after the totals, then cost facts and energy; the section numbers follow the new order (#73).
- Demo (`scripts/demo.py`): realistic, clearly fictional developer prompts with titles, branches, follow-ups and final messages instead of lorem ipsum, and the demo stores the top-turn text and context, so the demo report shows them (#73).

### Fixed

- Claude turns (#74): a `type: user` row with `isMeta: true` (skill bodies loaded by the Skill tool, `<local-command-caveat>` rows and other injected text) no longer starts a turn, so one real turn is no longer split into several and injected text no longer shows as the turn's prompt in `top --keep-text` or the turn context. Typed slash commands still count as user input. The Claude harness revision is bumped, so the next refresh re-reads Claude files once and corrects existing histories. Compaction summaries (`isCompactSummary`), interruption markers (`[Request interrupted by user…]`) and rows that hold only `<system-reminder>` blocks are not user inputs either.

## [1.9.0] - 2026-10-02

### Added

- `tokenatlas show` (#69): opens the latest report in the browser at once, without refreshing or rebuilding and without opening the history; prints where it is and how old it is, and says to run `tokenatlas open` when there is no report yet.

### Removed

- The checkout-only energy-monitor scripts and the `why` command line (#63). TokenAtlas is the product; the energy estimate (`tokenatlas/energy.py`, the report card and the `energy` insight) and `tokenatlas statusline` already replaced the parts that mattered. Removed from the repository root: `statusline.py`, `stepcount.py`, `advisor.py`, `analyze_tokens.py`, `api_test.py`, `codex_status.py`, `codex_stepcount.py`, `codex_with_summary.py`, `compare.py`, `energy_constants.py`, `interactive_export.py`, `pi_scanner.py`, `pi_status.py`, `pi_stepcount.py`, `plot_daily.py`, `sum_jsonl.py` and the `why.py` shim, with their tests (`test_pi_status.py`, `test_interactive_export.py`) and the matching README sections and CI step. They remain in git history up to tag `v1.8.0`.
- `tokenatlas/why.py` is no longer a command: its `main()`, the `--date` statusline-coverage reader and the text report are gone. The module keeps the Claude, Codex, Pi and OpenCode collectors that `refresh`, `report`, `overhead` and the turn context use; it was not renamed.
- `remote_sync.sh` no longer pulls the legacy `pi_journal.jsonl`, `pi_daily_rollup.jsonl`, `interactive_journal_raw.jsonl` and `interactive_rollup_raw.jsonl` with rsync (nothing reads them any more); it syncs history snapshots only, with the same timeouts and exit codes, and no longer needs `rsync`.

## [1.8.0] - 2026-10-01

### Added

- `tokenatlas statusline` (#62): the Claude Code statusline as a packaged command. Context and quota come live from Claude Code's payload; day, week and month tokens and energy come from the all-harness history through a small `statusline.json` cache that `refresh` (and so `open` and `collect`) writes next to the database, so the statusline never opens the database, makes no network call and uses no credentials. It appends the cache time when older than 45 minutes, omits totals when the cache is missing, prints a short fallback line on any error, and starts without importing the history modules. `tokenatlas statusline --setup` prints the `statusLine` settings entry and never edits the file.
- Where the report is saved is visible (#64): `tokenatlas open` and `report --html` print `Report: <path>` on stderr (the JSON on stdout is unchanged), a private report's footer shows where it is saved and how to reopen it (shared reports never contain a local path), `open --help` shows the resolved default path, and the README quick start says where the file is.
- Energy estimates in TokenAtlas (#61): an "Energi (uppskattning)" / "Energy (estimate)" card in the report that follows the page filters, and an `energy` fact in `tokenatlas insights` and the report's cost facts card. An order-of-magnitude proxy, not a measurement: the methodology's mid estimates per token class (`tokenatlas/energy.py`) x a Claude tier multiplier (haiku 0.3, sonnet 0.6, opus 1.0), rounded to 1, 2 or 5 per power of ten, with a mid / 3 to mid x 3 range. Models that are not a Claude tier are counted with multiplier 1 and the number of such requests is stated; incomplete observations make it a lower bound (`≥`).

## [1.7.0] - 2026-10-01

### Added

- Harness logs moved with the harness's own variable are found: `CLAUDE_CONFIG_DIR`, `CODEX_HOME` (sessions and `session_index.jsonl`), `PI_CODING_AGENT_DIR` and an absolute `XDG_DATA_HOME` (OpenCode); an explicit root still wins, and `doctor` reports each resolved root and its source (#52).

### Changed

- README: a quick start at the top (install with pipx or uv, `tokenatlas open`, why and how to schedule `tokenatlas collect`, what is read, what is opt-in, and that no skills, `AGENTS.md`, plugins or harness configuration are needed); the original energy monitor is its own section, and its "no cron jobs" sentence is limited to the statusline (#53).

## [1.6.1] - 2026-10-01

### Fixed

- `tokenatlas collect`: the report after the remote sync also uses `--max-age 1h`, so the report is built at most once an hour while only the data changes, as with the old shell collector; it was rebuilt on every run (about 90 s CPU each on 400k observations) (#49).

## [1.6.0] - 2026-10-01

### Changed

- `tokenatlas top` shows and `top --keep-text` stores the top 10 turns by default (was 5), and the report's "Costliest turns" card shows 10. An existing store keeps its recorded k; move it to 10 once with `tokenatlas top --keep-text -n 10`.
- `tokenatlas collect` runs its `top --keep-text` step with the store's recorded `-n` and `--by` instead of the defaults, so a chosen k is no longer reset and entries are no longer evicted; it never raises k on its own. A store without a valid recorded k/by (corrupt, unsafe or hand-edited) makes `collect` skip the step, log why and exit 1 without touching the file; the report shows no stored text for such a store.
- Stored prompt text and context outlive harness log cleanup (for example Claude Code's `cleanupPeriodDays`) while the turn stays in the top k; `top --forget-text` deletes it.

## [1.5.1] - 2026-10-01

### Fixed

- Remote sync with macOS `/usr/bin/rsync` (openrsync): a missing remote file is again a benign "not found" instead of an error that made `collect` exit 1 on every run (#43). openrsync prints a `receiver has empty file list` warning and no `rsync error:` summary; that warning is accepted only together with the sender's missing-file line for the requested file.

## [1.5.0] - 2026-10-01

### Added

- `tokenatlas collect` replaces the reference shell collector `scripts/collect.sh`: one scheduled command that refreshes, stores top-turn text if opted in, builds the conditional private report, runs the remote sync and rebuilds the report after every attempted sync. It takes a kernel lock (`flock`, `msvcrt.locking` on Windows) on `collect.lock`, so runs never overlap and a crashed run leaves nothing stale; a busy lock prints `collect: already running` and exits 0. `--remote tag:host`, `--remote-sync`, `--sync-timeout`, `--no-report`, `--lang`. The remote sync script now ships in the package as `tokenatlas/remote_sync.sh`; the repository-root `remote_sync.sh` is a shim.
- Cost facts: `tokenatlas insights [--days N | --start/--end] [--json]` prints deterministic, rule-based list-price facts (cost by model, a neutral price ladder of the same tokens at every model of the same provider (the model used is marked; no recommendation), cost by token class, input size per request, long-context premium, big turns, subagent share, fast/priority tier extra) with the computation and assumptions of each; no model, no interpretation, aggregate only. The report gets a "Kostnadsfakta" / "Cost facts" card for the last 30 days and all history, computed when the report is built, with measured/computed badges; shared reports apply the usual model-name redaction.
- Cost facts follow the report's reliability rules: ambiguous-identity observations are left out of every fact, incomplete ones make amounts lower bounds (`≥`) (the long-context premium and premium-tier extra cost, which are differences between price tiers, use complete requests only and state how many were left out), both counts and the pricing assumptions (with request counts) are stated per fact, the 30-day window ends at one captured `now`, and the price table used is named with its `retrieved_on` date.
- README: what TokenAtlas adds beyond the vendors' own tools, and what to use the vendor tools for.

### Changed

- `report_state` takes the UTC day of the rolling 30-day window, so a report is rebuilt once per day even when the history is unchanged.

### Fixed

- Remote sync can no longer hang on a stalled host (#39): `remote_sync.sh` bounds every ssh/scp/rsync call (connect timeout, keep-alive, `BatchMode`, rsync `--timeout`, `TOKENATLAS_SSH_OPTS`) and each host as a whole (`TOKENATLAS_HOST_TIMEOUT`, default 300 s; reported as `ERROR (timeout after Ns)`); `tokenatlas collect --sync-timeout` (default 600 s) bounds the whole sync and kills its process group. The script closes the signal window before its worker pid is recorded, and rsync exit 23 is a benign missing file only when the error names the remote path ("No such file or directory" for a local destination is now a failure).

## [1.4.0] - 2026-10-01

### Added

- Turn context: `top --keep-text` also stores, for the current top turns only and in the same 0600 `top-prompts.json` (now version 2; version 1 is still read and upgraded), the title (Claude `custom-title`, Codex `session_index` thread name, OpenCode session title, Pi `session_info` name), working directory, branch, repository, input count, initiating and follow-up inputs, final message, shell/edit/web/subagent counts, PR numbers and up to 5 commit subjects from local `git log --all` over the turn window. No network, no model calls. `top` prints up to four context lines per turn and `--json --with-text` adds `context`. Private reports get an "Inputs" column and an expandable context block per stored turn; shared reports carry only the input count and never any context text. See README "Top turns".
- Prompts are now called turns: `top` ranks the costliest turns (an initiating input plus everything it caused, including follow-up inputs and subagent work) and the report card is "Dyraste turerna" / "Costliest turns". The command name and JSON keys are unchanged.
- English report UI: `report --html` and `open` take `--lang auto|sv|en` (default `auto`: Swedish when the browser language starts with `sv`, otherwise English), and the report header has an SV/EN toggle that switches live and is remembered in `localStorage` (when available). Pseudonym labels in the payload are now language-neutral codes; the UI texts ship as a second compressed block (`report_i18n.json`).
- Release workflow `.github/workflows/publish.yml` publishes to PyPI with trusted publishing (no stored token) when a GitHub release is published, or on demand for an existing tag.

## [1.3.0] - 2026-09-30

### Added

- Top prompts: `tokenatlas top` ranks the costliest prompts (subagent work rolled up); opt-in `--keep-text` / `--forget-text` / `--with-text` manage `top-prompts.json` (0600, top prompts only, never in the database or snapshots); the report gets a "Dyraste prompterna" card that follows the filters, priced client-side from the token columns and a small list of unit-price classes (the report grows about 5%), with prompt previews in private reports only. See README "Top prompts".
- Pi observations get derived turn ids (Pi files are re-read once).

### Fixed

- Codex usage is attributed to the explicit turn ids of current rollouts; assistant and developer messages no longer start a new turn, which had split one prompt into many fragments. Stored turn ids are corrected on the next refresh, which re-reads Codex files once (about 2–3 minutes for 10k rollouts).

## [1.2.0] - 2026-09-30

### Added

- `tokenatlas refresh --all` (every harness from its default roots, missing ones `absent`, one JSON summary), a history `revision` counter and a report state marker (`tokenatlas-state`: option identity plus data revision and coverage; options are never throttled by `--max-age`) with `report --html --if-changed --max-age 1h` (skips without touching the file when unchanged or too recent), and `tokenatlas open` (refresh, private report, browser; reuses an unchanged report); see README "Keeping the report fresh".
- List-price cost per observation (`tokenatlas/pricing.py`, packaged `tokenatlas/prices.json` with verified 2026-09-29 prices and source URLs): input, 5m/1h cache writes, cache read and output priced separately, long-context tiers, Claude fast mode and US inference; unknown prices or tariff dimensions give `n/a`/partial, never zero. Costs are API-equivalent at list price, not what was paid.
- `tokenatlas session <id>`: a session tree (Claude subagents and Workflow runs, explicit children, inferred headless children, unassigned threads) with per-model tokens and cost, conductor overhead, and cost per passed unit from an optional outcomes file; `tokenatlas rate` records outcomes.
- Claude desktop Cowork transcripts (`local-agent-mode-sessions/*/*/local_*/.claude/projects`) are imported by `refresh --harness claude` with origin `local-agent`; `audit.jsonl` is never read.
- `tokenatlas snapshot` and `import` merge history from other machines (see `docs/remote-machines.md`); `remote_sync.sh` pulls it.
- `tokenatlas overhead`: per-harness context floor, fixed-context component sizes (instruction files, skill listing, MCP instructions, system prompt), skill uses and an estimated recurring re-read cost. Only sizes, names and counts are stored.
- Installable `energy-monitor` CLI for durable local usage history and offline Tokenatlas reports.
- Incremental, retained SQLite history for Claude Code, Codex, Pi, and OpenCode observations.
- Cross-harness attribution by project, session, turn, model, effort, agent, and origin.
- Offline HTML reporting with filters, drilldown, exports, and qualified cache-read-share comparisons.
- Wheel installation, reinstall, uninstall, and private-data retention smoke coverage.
- CI coverage for Python 3.10 through 3.13 across Linux, macOS, and Windows, plus Chromium and WebKit.

### Changed

- Renamed to TokenAtlas: command `tokenatlas` (`energy-monitor` remains a deprecated alias), package `tokenatlas`, data directory `~/.local/state/tokenatlas` (migrated automatically from `agentmon`).
- Claude observations record their tariff (speed, service tier, inference geography); the collector version is 5, so existing files are re-read once.
- History database schema 2: typed columns and a string dictionary cut storage roughly sevenfold (990 MB to 140 MB for 379,401 real observations); existing databases migrate automatically on first open.
- `why.py` defaults to all supported harnesses while retaining `--harness both` for Claude and Codex.
- Session identities are harness-scoped in summaries and reports.
- OpenCode reasoning is normalized as a subset of output while retained as a separate subtotal.
- Claude subagent transcripts are linked to their parent session from the transcript path.
- Claude output is flagged as a lower bound (`output_not_final`) when a request's transcript lacks the final usage row; the collector version is bumped so existing files are re-read.
- Hour and minute buckets are ordered by instant across DST changes.
- Tokenatlas embeds a gzip-compressed columnar payload decoded offline in the browser: a 379,401-observation history renders to 10.5 MB (private) or 7.2 MB (shared) instead of 270 MB, and loads in about 2 s.
- Summary cards use plain terms with a one-line explanation (Tokens totalt, Cache-träffar, Anrop, Output-tokens) and Swedish number abbreviations (mdr, milj.).

### Security

- History persistence uses an explicit allowlist and never stores prompts, assistant text, tool content, credentials, hostnames, or hardware identifiers. It generates a random local ID to scope synthetic identities to one database.
- Shared reports show provider, origin, effort, and model names only from explicit public allowlists and pseudonymize everything else, including fine-tune ids and host names; a custom endpoint reusing a public provider id with a family-like model name is still shown, so review shared reports.
- Metadata strings, including iteration `model` and `type`, must be bounded printable text or they are dropped.
- Shared reports pseudonymize project, session, turn, observation, and agent identities by default.
- Generated reports are standalone and make no network or model calls.

## [1.0.0] - 2026-05-30

- Initial Claude Code statusline release with token, cache, energy, and quota monitoring.
