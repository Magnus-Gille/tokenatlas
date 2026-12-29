"""Cost per outcome (TOKEN-95): what rated work cost, summed over every session in a date range.

`tokenatlas rate` stores one rating per unit of work in `outcomes.jsonl`. `sessions.efficiency` reads them for one root session;
this module aggregates them across sessions: cost and count per outcome, the share of rated cost that was redo or wrong, and cost
per passed unit, in total, per model and per harness. Local only: no model, no network, no interpretation.

Rules (documented in docs/sessions.md):
  * Only requests inside the window count, for both the rated cost and the coverage denominator, so the two are comparable.
  * A unit rated twice by name: the latest rating wins. A thread (with its descendants) in two differently named units: the
    unit with the latest rating owns it, so no cost is counted twice.
  * Cost is USD list price. A unit with no priced request is counted (`unpriced_units`) and kept out of every cost and share.
  * Coverage is rated list-price cost divided by all list-price cost in the window: a small rated sample is not a fact about
    all spend.
  * Malformed lines, and ratings whose session is not in the window, are counted and reported, never fatal.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from tokenatlas import sessions

SCHEMA = 1
OUTCOMES = sessions.OUTCOMES
BAD = ('redo', 'wrong')
THRESHOLD = 0.05  # rated share of list-price cost from which `insights` and the report show the summary: a presentation choice
MIN_UNITS = 3


def _usd(cost: dict[str, Any] | None) -> float | None:
    return float(cost['USD']) if cost and cost.get('USD') is not None else None


def _slot() -> dict[str, Any]:
    return {'units': 0, 'priced_units': 0, 'cost_usd': 0.0}


def _group() -> dict[str, Any]:
    return {'by_outcome': {o: _slot() for o in OUTCOMES}, 'units': 0, 'priced_units': 0, 'cost_usd': 0.0}


def _add(group: dict[str, Any], outcome: str, cost: float | None) -> None:
    slot = group['by_outcome'][outcome]
    slot['units'] += 1
    group['units'] += 1
    if cost is not None:
        slot['priced_units'] += 1
        slot['cost_usd'] += cost
        group['priced_units'] += 1
        group['cost_usd'] += cost


def _finish(group: dict[str, Any]) -> dict[str, Any]:
    by = group['by_outcome']
    cost = group['cost_usd']
    bad = sum(by[o]['cost_usd'] for o in BAD)
    passed = by['pass']
    group['bad_cost_usd'] = bad
    group['bad_share'] = bad / cost if cost > 0 else None
    group['cost_per_pass_usd'] = passed['cost_usd'] / passed['priced_units'] if passed['priced_units'] else None
    return group


def _windowed(records: list[dict[str, Any]], start: datetime | None, end: datetime | None) -> list[dict[str, Any]]:
    out = []
    for r in records:
        t = sessions._t(r['ts'])
        if (start is None or t >= start) and (end is None or t < end):
            out.append(r)
    return out


def _index_root_trees(inside: list[dict[str, Any]], price: Callable[[dict[str, Any]], Any],
                      by_root: dict[Any, list[Any]]) -> tuple[dict[str, Any], dict[Any, Any], dict[Any, set[str]]]:
    nodes, units, scope = {}, {}, {}
    for root in sorted(by_root):
        tree = sessions.build_tree(inside, f'{root[0]}:{root[1]}', price=price)
        index = {sessions.thread_key(n): n for n in sessions.iter_nodes(tree['root']) if n is not tree['root']}
        for n in sessions.iter_nodes(tree['root']):
            nodes.setdefault(sessions.thread_key(n), n)
        latest = {rank[2]['unit']: rank for rank in sorted(by_root[root], key=lambda x: (x[0], x[1]))}
        sess = {n['id'] for n in sessions.iter_nodes(tree['root']) if n['kind'] in ('main', 'child')}
        for name, (ts, n, item) in latest.items():
            units[(root, name)] = (ts, n, item, tree['root_key'], index)
            scope[(root, name)] = sess
    return nodes, units, scope


def _collect(inside: list[dict[str, Any]], price: Callable[[dict[str, Any]], Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve every rating against the trees of `inside`: the unit that owns each thread (latest rating wins, across roots)."""
    by_root, order = {}, 0
    outside = unresolved = 0
    for item in items:
        order += 1
        ts = item.get('ts') if isinstance(item.get('ts'), str) else ''
        try:
            root = sessions._resolve(inside, item['root_session'])
        except sessions.NotFound:
            outside += 1
            continue
        except ValueError:
            unresolved += 1
            continue
        by_root.setdefault(root, []).append((ts, order, item))
    nodes, units, scope = _index_root_trees(inside, price, by_root)
    warnings, owner = [], {}
    for uid, (_, _, item, root_key, index) in sorted(units.items(), key=lambda kv: (kv[1][0], kv[1][1])):
        for t in item['threads']:
            key = sessions._thread_key_of(t)
            if key == root_key or key not in index:
                warnings.append(f"{item['unit']}: unknown or coordination thread")
                continue
            for node in sessions.iter_nodes(index[key]):
                owner[sessions.thread_key(node)] = uid
    mine = {}
    for key, uid in owner.items():
        mine.setdefault(uid, []).append(nodes[key])
    return dict(units=units, owner=owner, scope=scope, mine=mine, warnings=warnings, outside=outside, unresolved=unresolved)


def _worst(a: str, b: str) -> str:
    return a if OUTCOMES.index(a) >= OUTCOMES.index(b) else b  # wrong > redo > partial > pass


def thread_key_of_record(r: dict[str, Any]) -> str:
    """The key of the thread a request belongs to, as `sessions.build_tree` names its nodes."""
    if r['harness'] == 'claude' and r.get('thread_kind') == 'subagent':
        found = next((m.group(1) for m in map(sessions._AGENT_FILE.search, map(sessions._slashed, r.get('sources') or ())) if m), None)
        return f"claude:agent:{found or r.get('agent')}"
    return f"{r['harness']}:{r['session']}"


def turn_outcomes(records: list[dict[str, Any]], price: Callable[[dict[str, Any]], Any],
                  items: list[dict[str, Any]], pairs: list[tuple[dict[str, Any], Any]]) -> dict[Any, str]:
    """{turn: worst outcome} for the turns whose requests ran in rated threads. Ownership is resolved over `records` (the whole history);
    `pairs` are (record, turn or None) for the requests that carry a turn card."""
    if not items:
        return {}
    got = _collect(records, price, items)
    out = {}
    for r, turn in pairs:
        uid = got['owner'].get(thread_key_of_record(r))
        if uid is None or turn is None:
            continue
        if r['harness'] == 'claude' and r.get('thread_kind') == 'subagent' and r['session'] not in got['scope'][uid]:
            continue  # a subagent key can be a bare agent type: it only counts inside the tree that was rated
        o = got['units'][uid][2]['outcome']
        if o:
            out[turn] = _worst(out[turn], o) if turn in out else o
    return out


def _unit_costs(owned_nodes: list[dict[str, Any]]) -> tuple[dict[str, float | None], dict[str, float | None], float | None]:
    by_model: dict[str, float | None] = {}
    by_harness: dict[str, float | None] = {}
    unit_cost, priced = 0.0, False
    for node in owned_nodes:
        for m, agg in node['own']['by_model'].items():
            c = _usd(agg['cost'])
            by_model.setdefault(m, None)
            by_harness.setdefault(node['harness'], None)
            if c is not None:
                priced = True
                unit_cost += c
                by_model[m] = (by_model[m] or 0.0) + c
                by_harness[node['harness']] = (by_harness[node['harness']] or 0.0) + c
    return by_model, by_harness, (unit_cost if priced else None)


def summarize(records: list[dict[str, Any]], price: Callable[[dict[str, Any]], Any],
              items: list[dict[str, Any]], start: datetime | None = None, end: datetime | None = None) -> dict[str, Any]:
    """Aggregate rated units across root sessions. `items` is a sessions.Outcomes list (v0/v1 lines of every root)."""
    inside = _windowed(records, start, end)
    total_cost, priced_requests = 0.0, 0
    for r in inside:
        c = _usd(sessions._aggregate([r], price)[0]['cost'])
        if c is not None:
            total_cost += c
            priced_requests += 1
    got = _collect(inside, price, items)
    units, mine, warnings, outside, unresolved = got['units'], got['mine'], got['warnings'], got['outside'], got['unresolved']
    total, models, harnesses = _group(), {}, {}
    units_n = 0
    for uid, (_, _, item, _, _) in units.items():
        if uid not in mine:
            continue
        units_n += 1
        by_model, by_harness, unit_cost = _unit_costs(mine[uid])
        _add(total, item['outcome'], unit_cost)
        for key, c in by_model.items():
            _add(models.setdefault(key, _group()), item['outcome'], c)
        for key, c in by_harness.items():
            _add(harnesses.setdefault(key, _group()), item['outcome'], c)
    rated = total['cost_usd']
    out = {'schema': SCHEMA, 'window': {'start': start and start.isoformat(), 'end': end and end.isoformat()},
           'units': units_n, 'unpriced_units': units_n - total['priced_units'],
           'rated_cost_usd': rated, 'total_cost_usd': total_cost,
           'coverage': rated / total_cost if total_cost > 0 else None,
           'requests': len(inside), 'priced_requests': priced_requests,
           'total': _finish(total),
           'by_model': {k: _finish(v) for k, v in sorted(models.items())},
           'by_harness': {k: _finish(v) for k, v in sorted(harnesses.items())},
           'malformed_lines': getattr(items, 'malformed', 0), 'skipped_lines': getattr(items, 'skipped', 0),
           'units_outside_window': outside, 'units_unresolved': unresolved, 'warnings': sorted(set(warnings)),
           'threshold': THRESHOLD, 'min_units': MIN_UNITS}
    out['shown'] = shown(out)
    return out


def shown(result: dict[str, Any]) -> bool:
    """Whether the report and `insights` show the summary: enough rated units covering enough of the cost in the window."""
    return bool(result['units'] >= MIN_UNITS and result['coverage'] is not None and result['coverage'] >= THRESHOLD)


def _money(x: float | None) -> str:
    return 'n/a' if x is None else f'${x:,.2f}'


def _pct(x: float | None) -> str:
    return 'n/a' if x is None else f'{x:.1%}'


def render_text(result: dict[str, Any]) -> str:
    w = result['window']
    span = f"{w['start'] or 'first request'} to {w['end'] or 'last request'}" if w['start'] or w['end'] else 'all history'
    lines = ['Cost per outcome (rated units, API-equivalent list price, not what was paid)', f'Window: {span}']
    cov = result['coverage']
    lines.append(f"{result['units']:,} units rated, covering {_pct(cov)} of list-price cost in this period "
                 f"({_money(result['rated_cost_usd'])} of {_money(result['total_cost_usd'])}).")
    if not result['units']:
        lines.append('No rated units in this window; rate work with `tokenatlas rate SESSION --unit NAME --thread KEY --outcome pass`.')
    elif not result['shown']:
        lines.append(f"Below the summary threshold ({result['min_units']} units and {_pct(result['threshold'])} coverage): do not read this as a fact about all spend.")
    if result['unpriced_units']:
        lines.append(f"{result['unpriced_units']:,} units have no priced request and are left out of every cost and share.")

    def block(title, group):
        by = group['by_outcome']
        lines.append(f'  {title}')
        for o in OUTCOMES:
            if by[o]['units']:
                lines.append(f"    {o:<8} {by[o]['units']:>4,} units  {_money(by[o]['cost_usd']):>12}")
        lines.append(f"    redo + wrong: {_money(group['bad_cost_usd'])} = {_pct(group['bad_share'])} of rated cost; cost per pass: {_money(group['cost_per_pass_usd'])}")
    if result['units']:
        lines.append('')
        block('All rated units', result['total'])
        for title, key in (('Per model', 'by_model'), ('Per harness', 'by_harness')):
            if result[key]:
                lines += ['', title + ':']
                for name, g in result[key].items():
                    block(name, g)
    for text, n in (('malformed outcome line(s) ignored', result['malformed_lines']), ('legacy unrated line(s) skipped', result['skipped_lines']),
                    ('rating(s) of a session outside this window', result['units_outside_window']),
                    ('rating(s) whose session id is ambiguous', result['units_unresolved'])):
        if n:
            lines.append(f'{n:,} {text}')
    lines += [f'warning: {w_}' for w_ in result['warnings']]
    return '\n'.join(lines)
