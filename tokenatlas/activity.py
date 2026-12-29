"""Tool, MCP/plugin, skill, and lines-of-code activity analytics across all five harnesses (TOKEN-240, TOKEN-241).

Reads local logs on demand through `turn_context.turn_context` (no network, no model calls, only paths recorded as
collected on this machine in `local`). Never retains source code, prompt text, file paths, or tool arguments: only
numeric counts and allowlisted tool/plugin/skill identifiers survive.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from tokenatlas import insights, prompt_store, prompts, provenance, turn_context
from tokenatlas.terminal import terminal_safe

KINDS = ('fresh_input', 'cache_write', 'cache_read', 'output')


def _t(value: object) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value


def _tz_name(tz: tzinfo | None) -> str:
    if tz is None:
        return datetime.now().astimezone().tzname() or 'local'
    key = getattr(tz, 'key', None)
    if isinstance(key, str) and key:
        return key
    if tz == timezone.utc:
        return 'UTC'
    return str(tz)


def _bucket(ts: object, by: str, tz: tzinfo | None) -> str:
    """Local calendar day, or the Monday of the local ISO week, as an ISO date."""
    dt = _t(ts)
    local_dt = dt.astimezone(tz) if tz is not None else dt.astimezone()
    d = local_dt.date()
    return (d - timedelta(days=d.weekday()) if by == 'week' else d).isoformat()


def _safe_map(mapping: object) -> dict[str, int]:
    if not isinstance(mapping, dict):
        return {}
    out = {}
    for k, v in mapping.items():
        if isinstance(k, str) and turn_context._SAFE_TOOL.match(k) and isinstance(v, int) and not isinstance(v, bool) and v > 0:
            out[k] = v
    return out


def _add_entity(store: dict[str, Any], counts: dict[str, int], harness: str, tokens: int, cost: float | None, cost_complete: bool) -> None:
    """Attribute a turn's tokens and list-price cost proportionally across observed calls within one category."""
    total_calls = sum(counts.values())
    if total_calls <= 0:
        return
    for name, count in counts.items():
        share = count / total_calls
        e = store.setdefault(name, {
            'name': name,
            'calls': 0,
            'turns': 0,
            'tokens_f': 0.0,
            'cost': 0.0,
            'priced_turns': 0,
            'cost_complete': True,
            'harnesses': set(),
        })
        e['calls'] += count
        e['turns'] += 1
        e['tokens_f'] += tokens * share
        e['harnesses'].add(harness)
        if cost is not None:
            e['cost'] += cost * share
            e['priced_turns'] += 1
        if not cost_complete:
            e['cost_complete'] = False


def _finalize_entities(store: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for e in store.values():
        rows.append({
            'name': e['name'],
            'calls': e['calls'],
            'turns': e['turns'],
            'tokens': int(round(e['tokens_f'])),
            'cost': e['cost'] if e['priced_turns'] > 0 else None,
            'cost_complete': e['cost_complete'] and e['priced_turns'] > 0,
            'harnesses': sorted(e['harnesses']),
        })
    rows.sort(key=lambda r: (-r['calls'], -r['tokens'], r['name']))
    return rows


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _collect_activity_turns(records: list[dict[str, Any]], assigned: Any, cost_of: Any) -> dict[Any, dict[str, Any]]:
    turns = {}
    for r, a in zip(records, assigned):
        if r.get('id_synthetic') or not a or not a[2]:
            continue
        key = (a[0], a[1], a[2])
        t = turns.get(key)
        dt = _t(r['ts'])
        if t is None:
            t = {
                'harness': a[0], 'session': a[1], 'turn_id': a[2],
                'tokens': 0, 'cost': 0.0, 'priced': 0, 'unpriced': 0, 'incomplete': 0,
                'first_ts': r['ts'], 'last_ts': r['ts'], 'first_dt': dt, 'last_dt': dt,
            }
            turns[key] = t
        toks = r.get('tokens') or {}
        t['tokens'] += sum(toks.get(k) or 0 for k in KINDS)
        c = cost_of(r)
        if c is None:
            t['unpriced'] += 1
        else:
            t['cost'] += c
            t['priced'] += 1
        if r.get('complete') is False:
            t['incomplete'] += 1
        if dt < t['first_dt']:
            t['first_dt'], t['first_ts'] = dt, r['ts']
        if dt > t['last_dt']:
            t['last_dt'], t['last_ts'] = dt, r['ts']
    return turns


def _activity_sources_by_turn(records: list[dict[str, Any]], assigned: Any, universe: Any, local_set: frozenset[str], memo: dict[Any, Any]) -> dict[Any, set[str]]:
    src_key = ('activity_sources', local_set)
    if src_key not in memo:
        src_map = {}
        u_recs, u_assn = universe if universe is not None else (records, assigned)
        if u_assn is None:
            u_assn = prompts.assign_prompts(u_recs)
        for r, a in zip(u_recs, u_assn):
            if a and a[2] and a[3] == 'own' and not r.get('id_synthetic'):
                srcs = [x for x in provenance.local_sources(r.get('sources')) if x in local_set]
                if srcs:
                    src_map.setdefault((a[0], a[1], a[2]), set()).update(srcs)
        memo[src_key] = src_map
    return memo[src_key]


def _extract_edit_loc(ctx: dict[str, Any]) -> tuple[int, int, int, int, bool]:
    act = ctx.get('activity') if isinstance(ctx.get('activity'), dict) else {}
    t_edits = act['edits'] if _is_int(act.get('edits')) else 0
    raw_failed = ctx.get('failed_edits')
    t_failed = raw_failed if _is_int(raw_failed) and raw_failed > 0 else 0
    t_effective_edits = max(0, t_edits - t_failed)
    has_lines = _is_int(act.get('lines_added')) and _is_int(act.get('lines_removed'))
    t_added = act['lines_added'] if has_lines else 0
    t_removed = act['lines_removed'] if has_lines else 0
    raw_ewl = ctx.get('edits_with_lines')
    t_ewl = min(raw_ewl, t_effective_edits) if _is_int(raw_ewl) and raw_ewl >= 0 else (t_effective_edits if has_lines else 0)
    return t_edits, t_ewl, t_added, t_removed, t_effective_edits > t_ewl


def _accumulate_harness_loc(harness_loc: dict[str, Any], harness: str, added: int, removed: int, edits: int, partial: bool, tokens: int, cost: float | None) -> None:
    h = harness_loc.setdefault(harness, {
        'harness': harness, 'lines_added': 0, 'lines_removed': 0, 'edits': 0,
        'lines_partial': False, 'tokens': 0, 'cost': 0.0, 'priced': 0,
        'edit_tokens': 0, 'edit_cost': 0.0, 'edit_priced': 0,
    })
    h['lines_added'] += added
    h['lines_removed'] += removed
    h['edits'] += edits
    h['lines_partial'] = h['lines_partial'] or partial
    h['tokens'] += tokens
    if cost is not None:
        h['cost'] += cost
        h['priced'] += 1
    if (added + removed) > 0:
        h['edit_tokens'] += tokens
        if cost is not None:
            h['edit_cost'] += cost
            h['edit_priced'] += 1


def _accumulate_bucket(buckets_store: dict[str, Any], bkey: str, n_tools: int, n_plugins: int, n_skills: int, t_plugins: dict[str, int], t_skills: dict[str, int], added: int, removed: int, edits: int, tokens: int, cost: float | None) -> None:
    b = buckets_store.setdefault(bkey, {
        'bucket': bkey, 'tool_calls': 0, 'plugin_calls': 0, 'skill_calls': 0,
        'plugins': {}, 'skills': {}, 'lines_added': 0, 'lines_removed': 0,
        'edits': 0, 'tokens': 0, 'cost': 0.0, 'priced': 0,
    })
    b['tool_calls'] += n_tools
    b['plugin_calls'] += n_plugins
    b['skill_calls'] += n_skills
    for pname, pcnt in t_plugins.items():
        b['plugins'][pname] = b['plugins'].get(pname, 0) + pcnt
    for sname, scnt in t_skills.items():
        b['skills'][sname] = b['skills'].get(sname, 0) + scnt
    b['lines_added'] += added
    b['lines_removed'] += removed
    b['edits'] += edits
    b['tokens'] += tokens
    if cost is not None:
        b['cost'] += cost
        b['priced'] += 1


def _finalize_loc_rows(harness_loc: dict[str, Any]) -> list[dict[str, Any]]:
    loc_rows = []
    for h in harness_loc.values():
        h_loc = h['lines_added'] + h['lines_removed']
        h_cost = h['cost'] if h['priced'] > 0 else None
        h_edit_cost = h['edit_cost'] if h['edit_priced'] > 0 else None
        loc_rows.append({
            'harness': h['harness'],
            'lines_added': h['lines_added'], 'lines_removed': h['lines_removed'],
            'net_lines': h['lines_added'] - h['lines_removed'],
            'edits': h['edits'], 'lines_partial': h['lines_partial'],
            'tokens': h['tokens'], 'cost': h_cost,
            'tokens_per_loc': (h['edit_tokens'] / h_loc) if h_loc > 0 else None,
            'cost_per_loc': (h_edit_cost / h_loc) if (h_loc > 0 and h_edit_cost is not None) else None,
        })
    loc_rows.sort(key=lambda r: (-(r['lines_added'] + r['lines_removed']), -r['tokens'], r['harness']))
    return loc_rows


def _finalize_bucket_rows(buckets_store: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for bkey in sorted(buckets_store):
        b = buckets_store[bkey]
        rows.append({
            'bucket': b['bucket'], 'tool_calls': b['tool_calls'],
            'plugin_calls': b['plugin_calls'], 'skill_calls': b['skill_calls'],
            'plugins': dict(sorted(b['plugins'].items(), key=lambda kv: (-kv[1], kv[0]))),
            'skills': dict(sorted(b['skills'].items(), key=lambda kv: (-kv[1], kv[0]))),
            'lines_added': b['lines_added'], 'lines_removed': b['lines_removed'],
            'net_lines': b['lines_added'] - b['lines_removed'],
            'edits': b['edits'], 'tokens': b['tokens'],
            'cost': b['cost'] if b['priced'] > 0 else None,
        })
    return rows


def _activity_notes(turns_sampled: int, turns_total: int, unreadable_turns: int, any_lines_partial: bool, turns_read: int, cost_complete: bool) -> list[str]:
    notes = [
        'Line counts reflect text written or replaced in observed edit/patch tool calls (not a git diff); shell-based edits are not counted.',
        'Tokens/LOC and $/LOC divide tokens and list-price cost of turns with observed edit lines by total changed lines (added + removed).',
        'Per-tool, plugin, and skill tokens and list-price costs are apportioned across calls observed in each sampled turn.',
    ]
    if turns_sampled < turns_total:
        notes.append(f'Sampled the {turns_sampled} largest of {turns_total} turns by tokens.')
    if unreadable_turns > 0:
        notes.append(f'{unreadable_turns} of {turns_sampled} sampled turns had no readable local log on this machine.')
    if any_lines_partial:
        notes.append('Some edit tool calls did not expose line payloads, so line counts are a lower bound.')
    if turns_read > 0 and not cost_complete:
        notes.append('Costs are API list-price lower bounds where some requests lack a price or final counters.')
    return notes


def _process_activity_turn(t: dict[str, Any], ctx: dict[str, Any], state: dict[str, Any], by: str, tz: tzinfo | None) -> None:
    state['turns_read'] += 1
    t_tokens = t['tokens']
    t_cost = t['cost'] if t['priced'] > 0 else None
    t_complete = t['unpriced'] == 0 and t['incomplete'] == 0 and t['priced'] > 0
    state['attributed_tokens'] += t_tokens
    if t_cost is not None:
        state['attributed_cost'] += t_cost
        state['priced_turns'] += 1
    if not t_complete:
        state['all_cost_complete'] = False
    t_tools, t_plugins, t_skills = _safe_map(ctx.get('tool_counts')), _safe_map(ctx.get('plugins')), _safe_map(ctx.get('skills'))
    n_tools, n_plugins, n_skills = sum(t_tools.values()), sum(t_plugins.values()), sum(t_skills.values())
    state['total_tool_calls'] += n_tools
    state['total_plugin_calls'] += n_plugins
    state['total_skill_calls'] += n_skills
    _add_entity(state['tools'], t_tools, t['harness'], t_tokens, t_cost, t_complete)
    _add_entity(state['plugins'], t_plugins, t['harness'], t_tokens, t_cost, t_complete)
    _add_entity(state['skills'], t_skills, t['harness'], t_tokens, t_cost, t_complete)
    t_edits, t_ewl, t_added, t_removed, t_partial = _extract_edit_loc(ctx)
    state['total_edits'] += t_edits
    state['total_edits_with_lines'] += t_ewl
    state['total_added'] += t_added
    state['total_removed'] += t_removed
    state['any_lines_partial'] = state['any_lines_partial'] or t_partial
    if (t_added + t_removed) > 0:
        state['edit_tokens'] += t_tokens
        if t_cost is not None:
            state['edit_cost'] += t_cost
            state['edit_priced_turns'] += 1
    _accumulate_harness_loc(state['harness_loc'], t['harness'], t_added, t_removed, t_edits, t_partial, t_tokens, t_cost)
    _accumulate_bucket(state['buckets'], _bucket(t['first_ts'], by, tz), n_tools, n_plugins, n_skills, t_plugins, t_skills, t_added, t_removed, t_edits, t_tokens, t_cost)


def _finalize_activity_totals(state: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    total_loc = state['total_added'] + state['total_removed']
    final_cost = state['attributed_cost'] if state['priced_turns'] > 0 else None
    final_edit_cost = state['edit_cost'] if state['edit_priced_turns'] > 0 else None
    cost_complete = state['all_cost_complete'] and state['turns_read'] > 0 and state['priced_turns'] == state['turns_read']
    totals = {
        'tool_calls': state['total_tool_calls'], 'plugin_calls': state['total_plugin_calls'],
        'skill_calls': state['total_skill_calls'], 'lines_added': state['total_added'],
        'lines_removed': state['total_removed'], 'net_lines': state['total_added'] - state['total_removed'],
        'edits': state['total_edits'], 'edits_with_lines': state['total_edits_with_lines'],
        'lines_partial': state['any_lines_partial'], 'attributed_tokens': state['attributed_tokens'],
        'attributed_cost': final_cost, 'cost_complete': cost_complete,
        'tokens_per_loc': (state['edit_tokens'] / total_loc) if total_loc > 0 else None,
        'cost_per_loc': (final_edit_cost / total_loc) if (total_loc > 0 and final_edit_cost is not None) else None,
    }
    return totals, cost_complete


def _scan_activity_turns(read_order: list[Any], sources_by_turn: dict[Any, set[str]], memo: dict[Any, Any], state: dict[str, Any], by: str, tz: tzinfo | None) -> None:
    with turn_context.reading_once():
        for key, t in read_order:
            sources = sources_by_turn.get(key)
            if not sources:
                state['unreadable_turns'] += 1
                continue
            if key not in memo:
                memo[key] = turn_context.turn_context(
                    t['harness'], sorted(sources), t['session'], t['turn_id'], t['first_ts'], t['last_ts']
                )
            ctx = memo[key]
            if prompt_store._blank(ctx):
                state['unreadable_turns'] += 1
                continue
            _process_activity_turn(t, ctx, state, by, tz)


def build_activity(
    records: list[dict[str, Any]],
    assigned: Any,
    table: dict[str, Any],
    *,
    local: Any = frozenset(),
    universe: Any = None,
    by: str = 'day',
    tz: tzinfo | None = None,
    max_turns: int = 200,
    memo: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate tool, plugin/MCP, skill, and observed edit LOC activity across sampled local turns.

    Returns only numeric counts and sanitized tool/plugin/skill names — never prompt text, source code, or paths.
    """
    if by not in ('day', 'week'):
        raise ValueError("by must be 'day' or 'week'")
    if not _is_int(max_turns) or max_turns < 0:
        raise ValueError('max_turns must be a non-negative integer')
    local_set = local if isinstance(local, frozenset) else frozenset(local or ())
    assigned = prompts.assign_prompts(records) if assigned is None else assigned
    memo = {} if memo is None else memo
    turns = _collect_activity_turns(records, assigned, insights.memo_cost(table, memo))
    sources_by_turn = _activity_sources_by_turn(records, assigned, universe, local_set, memo)
    turns_total = len(turns)
    chosen = sorted(turns.items(), key=lambda kv: (-kv[1]['tokens'], kv[1]['first_dt'], kv[0]))[:max_turns]
    turns_sampled = len(chosen)
    read_order = sorted(chosen, key=lambda kv: (kv[0][0], kv[0][1], kv[1]['first_dt']))
    state = {
        'turns_read': 0, 'unreadable_turns': 0, 'total_tool_calls': 0, 'total_plugin_calls': 0,
        'total_skill_calls': 0, 'total_added': 0, 'total_removed': 0, 'total_edits': 0,
        'total_edits_with_lines': 0, 'any_lines_partial': False, 'attributed_tokens': 0,
        'attributed_cost': 0.0, 'priced_turns': 0, 'edit_tokens': 0, 'edit_cost': 0.0,
        'edit_priced_turns': 0, 'all_cost_complete': True,
        'tools': {}, 'plugins': {}, 'skills': {}, 'harness_loc': {}, 'buckets': {},
    }
    _scan_activity_turns(read_order, sources_by_turn, memo, state, by, tz)
    totals, cost_complete = _finalize_activity_totals(state)
    return {
        'by': by, 'timezone': _tz_name(tz),
        'coverage': {'turns_read': state['turns_read'], 'turns_sampled': turns_sampled,
                     'turns_total': turns_total, 'unreadable_turns': state['unreadable_turns']},
        'totals': totals,
        'tools': _finalize_entities(state['tools']), 'plugins': _finalize_entities(state['plugins']),
        'skills': _finalize_entities(state['skills']), 'loc_by_harness': _finalize_loc_rows(state['harness_loc']),
        'buckets': _finalize_bucket_rows(state['buckets']),
        'notes': _activity_notes(turns_sampled, turns_total, state['unreadable_turns'], state['any_lines_partial'], state['turns_read'], cost_complete),
    }


def _fmt_tok(n: int | float | None) -> str:
    if n is None:
        return '-'
    if n >= 1_000_000:
        return f'{n / 1_000_000:.1f}M'
    if n >= 1_000:
        return f'{n / 1_000:.1f}k'
    return f'{n:,.0f}'


def _fmt_usd(v: float | None, complete: bool = True) -> str:
    if v is None:
        return '-'
    prefix = '' if complete else '>='
    return f'{prefix}${v:,.2f}'


def _fmt_usd_unit(v: float | None) -> str:
    if v is None:
        return '-'
    return f'${v:.4f}' if v < 0.01 else f'${v:.2f}'


def _table(headers: list[str], rows: list[list[str]], right_cols: set[int]) -> list[str]:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    def fmt_row(row):
        parts = []
        for i, cell in enumerate(row):
            parts.append(cell.rjust(widths[i]) if i in right_cols else cell.ljust(widths[i]))
        return '  '.join(parts).rstrip()
    return [fmt_row(headers), fmt_row(['-' * w for w in widths]), *(fmt_row(r) for r in rows)]


def _entity_section(title: str, items: list[dict[str, Any]], limit: int = 15) -> list[str]:
    if not items:
        return []
    rows = []
    for item in items[:limit]:
        rows.append([
            terminal_safe(item['name']),
            f"{item['calls']:,}",
            f"{item['turns']:,}",
            _fmt_tok(item['tokens']),
            _fmt_usd(item['cost'], item.get('cost_complete', True)),
            terminal_safe(','.join(item.get('harnesses') or ())),
        ])
    out = ['', f'{title} ({len(items)})']
    out.extend(_table(['Name', 'Calls', 'Turns', 'Tokens', 'List USD', 'Harnesses'], rows, {1, 2, 3, 4}))
    if len(items) > limit:
        out.append(f'  ... {len(items) - limit} more')
    return out


def render_activity_text(view: dict[str, Any]) -> list[str]:
    """Render `build_activity` output as concise, terminal-safe tables with honest coverage notes."""
    cov = view.get('coverage') or {}
    tot = view.get('totals') or {}
    lines = [
        f"Activity ({view.get('by', 'day')}, {terminal_safe(view.get('timezone') or 'local')}): "
        f"{cov.get('turns_read', 0)}/{cov.get('turns_sampled', 0)} turns read "
        f"(of {cov.get('turns_total', 0)} total)",
    ]
    if cov.get('turns_read', 0) == 0:
        lines.append('No readable local turn logs in this selection.')
        for note in view.get('notes') or ():
            lines.append(f'Note: {terminal_safe(note)}')
        return lines

    net = tot.get('net_lines', 0)
    net_s = f'+{net:,}' if net > 0 else f'{net:,}'
    partial = ' (partial)' if tot.get('lines_partial') else ''
    lines.append(
        f"Totals: {tot.get('tool_calls', 0):,} tools | {tot.get('plugin_calls', 0):,} plugin/MCP | "
        f"{tot.get('skill_calls', 0):,} skills | "
        f"+{tot.get('lines_added', 0):,} / -{tot.get('lines_removed', 0):,} ({net_s}) lines across "
        f"{tot.get('edits', 0):,} edits{partial}"
    )
    if tot.get('tokens_per_loc') is not None:
        lines.append(
            f"Efficiency: {_fmt_tok(tot.get('tokens_per_loc'))} tokens/LOC | "
            f"{_fmt_usd_unit(tot.get('cost_per_loc'))}/LOC "
            f"(attributed {_fmt_tok(tot.get('attributed_tokens'))} tokens, "
            f"{_fmt_usd(tot.get('attributed_cost'), tot.get('cost_complete', True))})"
        )

    lines.extend(_entity_section('Plugins / MCP', view.get('plugins') or (), limit=15))
    lines.extend(_entity_section('Skills', view.get('skills') or (), limit=15))
    lines.extend(_entity_section('Top Tools', view.get('tools') or (), limit=15))

    loc_rows = view.get('loc_by_harness') or ()
    if loc_rows:
        tbl = []
        for h in loc_rows:
            h_net = h['net_lines']
            h_net_s = f'+{h_net:,}' if h_net > 0 else f'{h_net:,}'
            mark = '*' if h.get('lines_partial') else ''
            tbl.append([
                terminal_safe(h['harness']),
                f"+{h['lines_added']:,}{mark}",
                f"-{h['lines_removed']:,}{mark}",
                h_net_s,
                f"{h['edits']:,}",
                _fmt_tok(h.get('tokens_per_loc')),
                _fmt_usd_unit(h.get('cost_per_loc')),
            ])
        lines.extend(['', 'Lines of Code by Harness'])
        lines.extend(_table(['Harness', '+Added', '-Removed', 'Net', 'Edits', 'Tok/LOC', '$/LOC'], tbl, {1, 2, 3, 4, 5, 6}))

    buckets = view.get('buckets') or ()
    if buckets:
        shown = buckets[-14:]
        tbl = []
        for b in shown:
            tbl.append([
                terminal_safe(b['bucket']),
                f"{b['tool_calls']:,}",
                f"{b['plugin_calls']:,}",
                f"{b['skill_calls']:,}",
                f"+{b['lines_added']:,}",
                f"-{b['lines_removed']:,}",
                f"{b['edits']:,}",
                _fmt_tok(b['tokens']),
            ])
        label = 'Week' if view.get('by') == 'week' else 'Day'
        lines.extend(['', f'Activity over Time (last {len(shown)} of {len(buckets)})'])
        lines.extend(_table([label, 'Tools', 'Plugins', 'Skills', '+Added', '-Removed', 'Edits', 'Tokens'], tbl, {1, 2, 3, 4, 5, 6, 7}))

    for note in view.get('notes') or ():
        lines.append(f'Note: {terminal_safe(note)}')
    return lines
