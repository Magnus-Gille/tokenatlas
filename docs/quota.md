# Subscription quota

On a subscription, list-price cost is not what you pay. What limits you is the vendor's usage limit, a percentage of a
rolling window. This page says what tokenatlas can observe about those limits, how it attributes them to turns, and
how its quota numbers are worded. Research for #94, retrieved 2026-10-03.

## Saved subscription readings

Reports may include `quota_status`, an optional list of the latest saved normalized readings. A
Claude rejection naming a time window is retained as exhausted (100%), as normalized by the
existing collector; no percentage is estimated from tokens or cost. Each row has
`harness` (`codex` or `claude`), nullable `account` and `plan_type`, `minutes` (`300` or `10080`),
nullable `used_percent`, nullable `resets_at`, and nullable `observed_at`; timestamps are UTC ISO
strings and percentages are finite and nonnegative. Codex can report usage above 100%; that reported
value is preserved, while the remaining percentage is floored at 0. The report page groups rows by harness, account and
plan, keeps the newest reading for each window, and shows missing windows as unavailable. It never
turns a missing or expired reading into 0% or 100%, and it does not collect live data. Readings older
than 30 minutes are labelled as the last known value. `account` is the existing payload name for
the reported limit ID, not a reliable identifier for a separate account. Plans and reported limits
stay separate; old scopes remain visibly stale rather than being assumed to be current subscriptions.

Choose **Subscriptions** to focus on this panel, or open the report with `#subscriptions` in its
URL. **Back to overview** restores the full dashboard. The panel uses account-wide readings and
does not follow the history filters. The countdown updates while the page is open; percentage
readings change only when a new report is generated from newly collected data. After a reported
reset passes, it shows **Awaiting a new reading**, without inventing a new allowance.

## What each agent exposes

| | Claude Code | Codex |
|---|---|---|
| Where | Statusline payload `rate_limits` (v2.1.80+, Pro/Max), live only; transcripts record `quotaLimits` only on a **rejected** request | Every `token_count` event in the rollout carries `rate_limits` |
| Windows | `five_hour` and `seven_day`, each `{used_percentage, resets_at}`; a window can be absent | `primary` and `secondary`, each `{used_percent, window_minutes, resets_at}`; the length is `window_minutes`, not the slot name |
| Resolution | Number 0–100, may be fractional (precision undocumented) | Whole percent in practice (the backend type is an integer) |
| Plan | Not in the payload | `plan_type` (`pro`, `prolite`, `team`, …) |
| Limit reached | Rejected request: `error: rate_limit`, `quotaLimits.rateLimitType` `five_hour` / `seven_day`, `resetsAt` | `rate_limit_reached_type` (`rate_limit_reached`, `workspace_*_credits_depleted`, `workspace_*_usage_limit_reached`) |
| Written to disk by the agent | Only the rejection rows | Yes, in every rollout |

Both are **account-wide**. Claude's limit is shared by claude.ai, Claude Desktop, Claude Code and Cowork. Codex local
messages and cloud tasks share one allowance. Usage on other devices, or in chat, moves the percentage too, and
tokenatlas does not see it.

No vendor publishes a conversion from tokens or messages to a percentage. Model, context length, reasoning effort,
tool use and caching all change how fast a limit is used.

Sources: support.claude.com articles 11647753 and 11145838; code.claude.com/docs/en/statusline, /costs, /errors;
the anthropics/claude-code CHANGELOG (v2.1.80 added `rate_limits`); learn.chatgpt.com/docs/pricing;
openai/codex `codex-rs/protocol` (`RateLimitSnapshot`, `RateLimitWindow`, `RateLimitReachedType`).

## Claude snapshots (on by default)

Claude Code's payload is only live, so `tokenatlas statusline` records it by default (since 1.14; opt out with
`--no-record-quota` or `TOKENATLAS_NO_QUOTA=1`; `--record-quota` is accepted and does nothing): it appends
`{ts, session, five_hour: {used_percent, resets_at}, seven_day: {...}}` to `claude-quota.jsonl` next to the history, when a
value changed. Privacy: local only, nothing is sent; the file is 0600 (symlinks refused), holds only values Claude Code already
shows in its statusline plus the timestamp and session id, and is pruned to the last 60 days above 5 MB; a failure never
changes the status line. `tokenatlas doctor` reports whether recording is active. A reading is the counter
after its session's latest request, so the join places it at that request (within 5 minutes; an idle reading belongs to no turn)
and the shares then follow the same rules as for Codex. Coverage:

- Snapshots exist only while a Claude Code UI session with a statusline is open. `claude -p`, SDK runs, claude.ai chat, the Claude desktop app's Code tab and cloud
  sessions are not recorded (TOKEN-218): a person who works there has Claude requests but no readings, and `tokenatlas doctor` warns once requests run more than 2 days past the last snapshot (`claude_quota.silence`).
  Automatic budgets then rest on old windows; `quota show` marks one `STALE` when a whole window has passed without a newer point.
- The values are account-wide: use on claude.ai, Desktop, Cowork or another machine moves them, and is not in the logs.
- A window can be absent from the payload, and a value can be stale after a reset while the session is idle.
- A turn with a request after its last reading has no upper bound (that request may have moved the counter further): it shows a lower bound, "≥ 4%", or is unknown when the lower bound floors to 0. It is never observed.

## How well does list price predict the percentage?

This was measured on one owner's Codex history (January to October 2026: 379,546 deduplicated `token_count` events
and 76 weekly windows that moved at least 5 percentage points). List-price cost per 1% of a weekly window:

| Plan | Windows | Median USD per 1% | Interquartile range |
|---|---|---|---|
| pro | 28 | 9.38 | 5.75–14.70 |
| team | 34 | 0.57 | 0.36–0.92 |
| prolite | 5 | 0.35 | 0.08–2.46 |

Within one plan, the dollars per percent vary by a factor of 2–3 between weeks. Across 12-hour bins, list-price cost
explains under 10% of the variance in percentage movement (R² 0.09; output tokens 0.11). Usage that tokenatlas cannot
see (other machines, cloud tasks) and unpriced models (13% of events) account for part of this.

**Consequences:**

1. A turn's share is primarily **observed**: the percentage before the turn compared with the percentage at its last
   request, in the same window.
2. When turns overlap, there is no single number for a turn, because list price predicts the movement so poorly (R² 0.09).
   tokenatlas gives a **range** that needs no prices (#131): the **lower** bound is the counter movement in the steps
   where the turn was the only active participant, the **upper** bound all the movement in the steps where it was active
   at all, alone or shared. Whatever way the shared steps were really split lies between them; across a window the lower
   bounds add up to at most its movement and the upper bounds to at least it. These are bounds on how the **observed account
   movement** is attributed among the turns tokenatlas logged, and they hold only if every participant is in the logs: usage on
   other devices, in chat or in cloud tasks moves the same counter, so a turn's real usage can be lower than its lower bound.
   A turn with a request after its last reading has no upper bound (that request may have moved the counter further): it shows
   "≥ 4%" (sv "≥ 4 %"), or is unknown when even the lower bound is 0. A turn that was alone in every step that
   moved the counter has lower = upper and is **observed** (`~3%`). Unpriced participants do not matter for the bounds.
   Only a turn that crosses a reset or a real counter drop, or has no reading before its first request, stays unknown.
   When the range is at most 5 points wide it also shows a point estimate, the shared steps split by what each
   participant's own requests in the step cost (an unpriced request weighed by its tokens at the window's average price),
   as "≈ 9% (7–11%)". It never multiplies a turn's cost by a fixed dollars-per-percent rate.
3. A user calibration (#93, `tokenatlas quota`) is shown with its spread, and is valid only for the plan and model mix it was
   made on. A reading is the used percentage the user copied from `/usage` or the Codex limits display, with the list price
   tokenatlas saw in that window; budget = cost seen / used, and several readings give the median and the min-max range. A
   turn without an observed share or a range is then labeled **calibrated**: "≈ 4% of your weekly Claude limit (your
   calibration, 2026-10-03)", a turn's list price over the derived budget, in whole percent. It never replaces an observed or
   estimated share. Usage outside the logs (chat, other machines, cloud tasks) is in the percentage read but not in the cost seen, so the budget comes
   out too small and shares too large in the windows it was calibrated on, and in the window you are in now the logged turns' shares can add up to less than the
   vendor's meter (TOKEN-218: `tokenatlas quota show --used 43%` prints that gap, read-only); a change of model mix drifts it. Do not store a reading
   taken while much of your usage is invisible (cloud sessions, the desktop app) as a calibration: it would bake the hidden usage into the budget and inflate every share. A turn with unpriced, incomplete or ambiguous requests shows a
   floor ("≥ 3%"), never "< 1%". Shared reports carry no calibrated shares.
4. Without any manual input (#116), tokenatlas calibrates itself from evidence already in the history, at report, `top` and `quota show`
   time, and stores nothing. A **limit hit** (a rejected Claude request at 100% with `resets_at`, or a Codex `window_full` hit) says the
   window was full: the list-price cost it saw in the window (Claude: `[resets_at - window, hit]`) is "100% = $X". Claude **statusline
   snapshots** (#92) give "rise of Δ points = $Y": per window instance a reading is compared with an anchor reading, and once the
   percentage has risen by at least 5 points the cost since the anchor over Δ/100 is one point (then the anchor moves; lower readings
   from a stale session never move it). Windows with less than $0.50 of cost, with an unpriced request, with an ambiguous (synthetic id)
   request left in, or on another provider are skipped and counted, never guessed. So are a hit under another limit id (a per-model limit such as `codex_bengalfox`: `other_limit`) and a Claude window instance with more than one account's counter (`ambiguous`, as in the shares' counter split); a turn that ran under another limit id gets no budget of the default limit. The budget per harness and window is the median of
   the points in the last 8 windows, with count and spread. It is **used for shares only with enough consistent evidence**: at least
   `AUTO_MIN_POINTS = 3` points from at least `AUTO_MIN_WINDOWS = 2` distinct windows, and the largest point at most `AUTO_MAX_SPREAD = 4`
   times the smallest. Otherwise `quota show` lists it as not used ("not enough evidence yet (1 of 3 points)", "points disagree too much
   (spread ×5.0)") and turns get no automatic share. An automatic share above 100% of one window is never shown as a number ("share
   unknown: the automatic estimate does not fit this turn"); `quota show` counts such turns. Manual calibration is unchanged. The share
   text names the evidence: "(estimated from 5 limit hits)", "12 statusline readings" or both. Manual readings and `quota set` always win, and are never mixed with an
   automatic budget of the same harness. A turn with no observed, estimated or manually calibrated share then gets an
   **auto-calibrated** share: "≈ 4% of the weekly Claude limit (estimated from your limit hits)" (or "... statusline readings"), whole
   percent, "≥" when a request is unpriced, incomplete or ambiguous, and never "< 1%" for a floor. Codex uses only its `window_full`
   hits, as a fallback for a turn without a snapshot-based share. Bias: usage the logs do not see (claude.ai chat, other machines)
   makes every point and so the budget too small and the share too large; a limit hit's cost is only what the logs saw. Shared
   reports carry no automatic shares or budgets. `tokenatlas quota show` lists the automatic budgets separately (`automatic` in `--json`).

## Wording rules

- Say "~3% of the weekly Codex limit (observed)" (Claude: "~6% of the 5-hour Claude limit"; sv "5-timmarsgränsen för Claude", "veckogränsen för Claude") Never show decimals for a whole-percent counter.
  Show "< 1%" when the counter did not move.
- Bounds are displayed so they never claim more than the evidence: the lower end is rounded down and the upper end up ("3.6 to 9.2 points" reads "3–10%"), and a one-sided bound is floored ("≥ 3%", never "≥ 4%"). `--json` keeps two decimals, lower rounded down and upper up. An observed share or a point estimate rounds normally.
- A turn that overlapped others shows its range, "2–28% of the weekly Codex limit (shared with 4 turns)" (sv "2–28 % av veckogränsen för Codex
  (delad med 4 turer)"); a lower bound of 0 reads "< 1%–28%". A point appears only for a narrow range (at most 5 points), "≈ 9% (7–11%)", and
  never alone for a wider one. Never present a point for a shared turn as a measurement.
- A calibrated share is always "≈", says "your calibration" and its date, and is never called exact or observed. An auto-calibrated one says "estimated from your limit hits / statusline readings" instead.
- Name a window by its length (`window_minutes`, or Claude's `five_hour` / `seven_day`), never by the `primary` /
  `secondary` slot.
- "Share of what tokenatlas saw" is not "share of your limit". When a section adds up costs inside a window, say so.
- Do not state token or message caps per plan, peak-hour rules, or model weightings: none are published.
- A rate-limit rejection is a fact ("hit the 5-hour limit at 14:02, resets 19:00"). What filled the window is a
  ranking of what tokenatlas saw in it.

## Subscription plans and inferred accounts

The report's Subscription filter and column, `top --plan PLAN`, and the
`insights --json` subscriptions summary separate requests by their recorded
plan. Codex requests without a plan inherit the nearest dated plan snapshot in
the same session, including a snapshot outside the selected report period.
Without such a snapshot the plan is unknown. Business uses the raw `team` value;
Pro Lite uses `prolite`. Tooltips retain the raw plan value. Claude remains
unknown when its logs do not name a plan. Plan names identify products, not people.

Every request contributes to exactly one plan's cost. A turn that contains
requests under several plans contributes to each relevant plan's turn count,
so turn counts can overlap. Costs are list-price equivalents, not subscription
fees or charges; unpriced usage stays explicitly unpriced.

When concurrent sessions repeatedly report incompatible counters on the same
plan, TokenAtlas can distinguish their observed quota windows as inferred
accounts, such as Pro (account 1) and Pro (account 2). The numbers are stable
within the rendered window instance, but cannot identify or track a person
across resets, five-hour versus weekly windows, or different reports. A single
counter does not prove there is only one account. The subscription status still
uses each counter's latest raw provider reading, not its peak or an estimated
cost share. No credential files, account IDs or email addresses are read.
Shared reports retain known public plan names and pseudonymize custom names.
