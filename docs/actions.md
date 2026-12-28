# Next actions

`tokenatlas actions [--days N | --start ISO --end ISO] [--json]` and the report section "Next actions" turn
cost facts into experiments you can copy. They are investigations, not verdicts: no estimated savings, no claim about
bills or subscription quota, no claim that a cheaper model or delegation is better. No model call, no network, nothing is
executed; copying the text is the end of the action.

Each action has a stable rule id, the fact it comes from and the numbers it uses (`evidence`, each a value of that fact),
the observation window and coverage, why it appears, an experiment and a copy-ready prompt or checklist. A rule whose
evidence is missing produces nothing; empty or unpriced data says so (`reason`).

| Rule | Fact | Appears when (presentation choices, not validated waste detectors) |
|---|---|---|
| `split_big_turns` | `big_turns` | at least 3 big turns hold at least 25% of the attributed turn cost |
| `compare_fast_tier` | `premium_tiers` | at least 10 fast or priority requests with at least $1 extra list-price cost |
| `compare_models` | `price_comparison` | a model with at least 20% of cost and at least $5, and a same-provider model at 50% or less of its list price for the same tokens |

Ranking is deterministic: by the list-price cost the evidence involves, then rule id; one action per rule (for
`compare_models` only the costliest gap). Prompts are templates with `[PLACEHOLDERS]` for you to fill in: prompt text,
project names, paths, session ids and tool output are never interpolated, only the aggregate numbers and public model
names of the facts. Same-token repricing does not establish equivalent quality, and the text says so.

In the report the list is computed once per window (last 30 days, all history) over the report's scope and does not
follow the page's filters; the section says which window it uses. `--json` returns `tokenatlas.actions/1` with the keys,
parameters, evidence and the rendered English text; the report carries keys and parameters and renders Swedish or
English itself. Cache actions wait for the cache-cause evidence of `tokenatlas cache`, and rated-outcome summaries live in
`tokenatlas outcomes`: neither is duplicated here.
