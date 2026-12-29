"""Next actions (TOKEN-106): copy-ready experiments tied to cost facts.

A small, canonical list of investigations derived from the cost facts of `insights.cost_facts`. Every action cites the fact it comes
from and the numbers it uses; a rule whose evidence is missing produces nothing. Actions are experiments to run, not verdicts: no
estimated savings, no claim about bills or quota, no claim that a cheaper model or delegation is better.

Rules (thresholds are presentation choices, not validated waste detectors):
  split_big_turns   fact big_turns: at least MIN_BIG_TURNS turns at or above the big-turn threshold carry at least BIG_TURN_SHARE
                    of the attributed turn cost.
  compare_fast_tier fact premium_tiers: at least MIN_TIER_REQUESTS requests at a fast or priority tier with at least MIN_TIER_EXTRA_USD
                    extra list-price cost over the standard tier.
  compare_models    fact price_comparison: a model that carries at least MIN_SHARE of the cost (and at least MIN_MODEL_COST_USD), and a model of the same provider whose
                    list price for the same tokens is at most LADDER_RATIO of it. Only the costliest such model is offered.

Ranking is deterministic: by the list-price cost the evidence involves (descending), then by rule id. One action per rule. The prompt
templates hold placeholders in [BRACKETS] for the user to fill in; no prompt text, project name, path, session id or tool output is
ever interpolated, only the aggregate numbers and public model names of the facts. No model calls, no network, nothing is executed:
copying the text is the endpoint.
"""
from __future__ import annotations

from typing import Any

from tokenatlas import insights

SCHEMA = 1
MIN_BIG_TURNS, BIG_TURN_SHARE = 3, 0.25
MIN_TIER_REQUESTS, MIN_TIER_EXTRA_USD = 10, 1.0
MIN_SHARE, LADDER_RATIO, MIN_MODEL_COST_USD = 0.20, 0.5, 5.0
THRESHOLDS = dict(min_big_turns=MIN_BIG_TURNS, big_turn_share=BIG_TURN_SHARE, min_tier_requests=MIN_TIER_REQUESTS,
                  min_tier_extra_usd=MIN_TIER_EXTRA_USD, min_model_share=MIN_SHARE, min_model_cost_usd=MIN_MODEL_COST_USD, ladder_ratio=LADDER_RATIO)
RULES = ('split_big_turns', 'compare_fast_tier', 'compare_models')


def _facts(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f['id']: f for f in result['facts']}


def _split_big_turns(f: dict[str, Any]) -> dict[str, Any] | None:
    v = f['values']
    if v['count'] < MIN_BIG_TURNS or v['share'] < BIG_TURN_SHARE:
        return None
    return dict(fact_ids=['big_turns'], evidence_cost_usd=v['cost'],
                params=dict(count=v['count'], turns=v['turns'], threshold_usd=v['threshold'], cost_usd=v['cost'], attributed_usd=v['attributed_cost'], share_pct=v['share']),
                evidence=[dict(fact='big_turns', key=k, value=v[k]) for k in ('count', 'turns', 'threshold', 'cost', 'attributed_cost', 'share')])


def _compare_fast_tier(f: dict[str, Any]) -> dict[str, Any] | None:
    v = f['values']
    if v['requests'] < MIN_TIER_REQUESTS or v['extra'] < MIN_TIER_EXTRA_USD:
        return None
    return dict(fact_ids=['premium_tiers'], evidence_cost_usd=v['extra'],
                params=dict(requests=v['requests'], tiers=', '.join(v['tiers']), actual_usd=v['actual'], standard_usd=v['standard'], extra_usd=v['extra']),
                evidence=[dict(fact='premium_tiers', key=k, value=v[k]) for k in ('requests', 'tiers', 'actual', 'standard', 'extra')])


def _compare_models(f: dict[str, Any]) -> dict[str, Any] | None:
    best = None
    for m in f['values']['models']:
        if m['share'] < MIN_SHARE or m['cost'] < MIN_MODEL_COST_USD:
            continue
        cheaper = [x for x in m['ladder'] if not x['actual'] and m['cost'] > 0 and x['cost'] <= LADDER_RATIO * m['cost']]
        if not cheaper:
            continue
        alt = min(cheaper, key=lambda x: (x['cost'], x['name']))
        gap = m['cost'] - alt['cost']
        if best is None or (gap, m['name']) > (best[0], best[1]['name']):
            best = (gap, m, alt)
    if best is None:
        return None
    gap, m, alt = best
    return dict(fact_ids=['price_comparison'], evidence_cost_usd=gap,
                params=dict(model=m['name'], model_usd=m['cost'], share_pct=m['share'], alt=alt['name'], alt_usd=alt['cost'], requests=m['priced_requests']),
                evidence=[dict(fact='price_comparison', key='models[].' + k, value=val) for k, val in
                          (('name', m['name']), ('cost', m['cost']), ('share', m['share']), ('priced_requests', m['priced_requests']), ('ladder.name', alt['name']), ('ladder.cost', alt['cost']))])


_BUILDERS = {'split_big_turns': ('big_turns', _split_big_turns), 'compare_fast_tier': ('premium_tiers', _compare_fast_tier), 'compare_models': ('price_comparison', _compare_models)}


def _text(value: Any, key: str) -> str:
    """The same formatting the page applies: `_usd` money, `_pct` share of 1, everything else a plain number or text."""
    if key.endswith('_usd'):
        return insights._usd_text(value)
    if key.endswith('_pct'):
        return insights._pct(value)
    return insights._num(value)


def render(action: dict[str, Any], field: str) -> str:
    """English text of one action field (title, why, experiment, prompt) with its numbers filled in."""
    params = {k: _text(v, k) for k, v in action['params'].items()}
    return insights.say(f"nx_{action['id']}_{field}", params)


def build(result: dict[str, Any]) -> dict[str, Any]:
    """Actions for one cost_facts result. Empty, unpriced or thin data yields `actions: []` and says why in `reason`."""
    facts = _facts(result)
    found = []
    for rule in RULES:
        fact_id, rule_fn = _BUILDERS[rule]
        if fact_id not in facts:
            continue
        hit = rule_fn(facts[fact_id])
        if hit:
            found.append(dict(id=rule, title_key=f'nx_{rule}_title', why_key=f'nx_{rule}_why', experiment_key=f'nx_{rule}_experiment', prompt_key=f'nx_{rule}_prompt',
                              lower_bound=bool(facts[fact_id]['values'].get('lower_bound')), **hit))
    found.sort(key=lambda a: (-a['evidence_cost_usd'], RULES.index(a['id'])))
    for n, a in enumerate(found, 1):
        a['rank'] = n
    reason = None
    if not found:
        reason = 'no_priced_requests' if not result['priced_requests'] else 'no_rule_matched'
    return dict(schema=SCHEMA, window=result['window'], requests=result['requests'], priced_requests=result['priced_requests'],
                unpriced_requests=result['unpriced_requests'], price_table=result['price_table'], thresholds=THRESHOLDS,
                static_window=True, actions=found, reason=reason)


def with_text(built: dict[str, Any]) -> dict[str, Any]:
    """Add the rendered English texts to each action (CLI output); the report keeps keys and params and renders them in its own languages."""
    out = dict(built)
    out['actions'] = [dict(a, text={f: render(a, f) for f in ('title', 'why', 'experiment', 'prompt')}) for a in built['actions']]
    return out


def render_text(built: dict[str, Any]) -> str:
    w = built['window']
    span = f"{w['start'] or 'the first request'} to {w['end'] or 'the last request'}" if w['start'] or w['end'] else 'all history'
    out = ['Next actions: experiments to try, derived from your cost facts (no model call, no verdict, no savings estimate)',
           f"Window: {span}. Requests: {built['requests']:,} ({built['priced_requests']:,} with a complete USD list price, {built['unpriced_requests']:,} without)."]
    if not built['actions']:
        out.append('No action applies to this window: ' + {'no_priced_requests': 'there is no priced request to base one on.',
                                                          'no_rule_matched': 'no cost fact passes the thresholds below.'}[built['reason']])
        t = built['thresholds']
        out.append(f"Thresholds (presentation choices): {t['min_big_turns']}+ big turns holding {t['big_turn_share']:.0%}+ of turn cost; "
                   f"{t['min_tier_requests']}+ fast-tier requests costing ${t['min_tier_extra_usd']:.2f}+ extra; a model with {t['min_model_share']:.0%}+ of cost (${t['min_model_cost_usd']:.2f}+) and a same-provider model at {t['ladder_ratio']:.0%} or less.")
        return '\n'.join(out)
    for a in built['actions']:
        out += ['', f"{a['rank']}. {a['text']['title']}  [{a['id']}; from fact: {', '.join(a['fact_ids'])}{'; lower bound' if a['lower_bound'] else ''}]",
                f"   Why: {a['text']['why']}", f"   Experiment: {a['text']['experiment']}", '   Copy-ready prompt:']
        out += ['     ' + line for line in a['text']['prompt'].splitlines()]
    out += ['', 'Thresholds are presentation choices, not validated waste detectors. Same-token repricing does not establish equivalent quality.']
    return '\n'.join(out)
