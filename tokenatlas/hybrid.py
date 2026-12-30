"""Hybrid L1 + local delegation net-savings view (TOKEN-317).

Pairs local-provider worker sessions (e.g. Mistral Vibe on M5) with cloud L1
orchestration/review observations in the same project and time window to report:
  - Gross local tokens, prefix cache hit rate, and avoided cloud list-price cost
    (evaluated at a configurable reference cloud model's per-class rates),
  - Actual L1 cloud supervision/review cost in the paired window,
  - Net cloud tokens & USD saved (avoided cloud cost minus L1 overhead).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from tokenatlas import insights

DEFAULT_REF_MODEL = 'claude-sonnet-4-5'
DEFAULT_PAD_MINUTES = 30
TOKEN_CLASSES = ('fresh_input', 'cache_read', 'cache_write', 'output')


def _parse_ts(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def _canon_provider(provider: object, table: dict[str, Any]) -> str:
    raw = str(provider or 'unknown')
    aliases = table.get('provider_aliases') or {}
    return str(aliases.get(raw, raw))


def _local_provider_set(table: dict[str, Any], extra_local: list[str] | None = None) -> set[str]:
    base = {str(p).lower() for p in (table.get('local_providers') or ())}
    for p in extra_local or ():
        base.add(str(p).lower())
    return base


def resolve_ref_model(table: dict[str, Any], ref_model: str | None = None) -> dict[str, Any]:
    """Find the reference cloud model entry in `table` (by `model`, `provider/model`, or alias)."""
    wanted = (ref_model or DEFAULT_REF_MODEL).strip()
    provider_filter: str | None = None
    model_name = wanted
    if '/' in wanted:
        provider_filter, model_name = wanted.split('/', 1)
    models = table.get('models') or []
    for entry in models:
        if provider_filter and entry.get('provider') != provider_filter:
            continue
        aliases = entry.get('aliases') or ()
        if entry.get('model') == model_name or model_name in aliases:
            return entry
    if ref_model is None:
        for entry in models:
            if 'sonnet' in str(entry.get('model', '')).lower():
                return entry
    raise ValueError(f'reference model not found in price table: {wanted}')


def _rate_for(entry: dict[str, Any], key: str) -> float:
    if key == 'cache_write':
        val = entry.get('cache_write')
        if val is None:
            val = entry.get('cache_write_5m')
        if val is None:
            val = entry.get('input')
        return float(val or 0.0)
    val = entry.get(key)
    if val is None and key == 'cache_read':
        val = entry.get('input')
    return float(val or 0.0)


def equivalent_cloud_cost(tokens: dict[str, int], ref_entry: dict[str, Any]) -> float:
    """List-price USD equivalent of `tokens` at `ref_entry`'s per-million rates (respecting cache reads)."""
    fresh = tokens.get('fresh_input', 0)
    cache_read = tokens.get('cache_read', 0)
    cache_write = tokens.get('cache_write', 0)
    output = tokens.get('output', 0)
    return (
        fresh * _rate_for(ref_entry, 'input')
        + cache_read * _rate_for(ref_entry, 'cache_read')
        + cache_write * _rate_for(ref_entry, 'cache_write')
        + output * _rate_for(ref_entry, 'output')
    ) / 1e6


def _record_tokens(r: dict[str, Any]) -> dict[str, int]:
    toks = r.get('tokens') or {}
    return {k: int(toks.get(k) or 0) for k in TOKEN_CLASSES}


def _cache_hit_rate(fresh: int, cache_read: int) -> float | None:
    total_in = fresh + cache_read
    return (cache_read / total_in) if total_in > 0 else None


def _group_local_sessions(
    local_rows: list[tuple[datetime, dict[str, Any]]],
    ref_entry: dict[str, Any],
) -> list[dict[str, Any]]:
    by_session: dict[tuple[str, str], dict[str, Any]] = {}
    for ts, r in local_rows:
        proj = str(r.get('project_id') or 'unknown')
        sess = str(r.get('session') or 'unknown')
        key = (proj, sess)
        g = by_session.get(key)
        if g is None:
            started = _parse_ts(r.get('session_started_at')) or ts
            g = by_session[key] = {
                'project_id': proj,
                'project_label': str(r.get('project_label') or proj),
                'session': sess,
                'harness': str(r.get('harness') or 'unknown'),
                'models': set(),
                'start': started,
                'end': ts,
                'requests': 0,
                'tokens': dict.fromkeys(TOKEN_CLASSES, 0),
            }
        started = _parse_ts(r.get('session_started_at'))
        if started is not None and started < g['start']:
            g['start'] = started
        if ts < g['start']:
            g['start'] = ts
        if ts > g['end']:
            g['end'] = ts
        g['requests'] += 1
        if r.get('model'):
            g['models'].add(str(r['model']))
        rt = _record_tokens(r)
        for k in TOKEN_CLASSES:
            g['tokens'][k] += rt[k]
    out = []
    for g in sorted(by_session.values(), key=lambda x: (x['start'], x['project_id'], x['session'])):
        toks = g['tokens']
        total_tok = sum(toks.values())
        out.append({
            **g,
            'models': sorted(g['models']),
            'total_tokens': total_tok,
            'cache_hit_rate': _cache_hit_rate(toks['fresh_input'], toks['cache_read']),
            'avoided_cloud_usd': equivalent_cloud_cost(toks, ref_entry),
        })
    return out


def _cluster_project_sessions(sessions: list[dict[str, Any]], pad: timedelta) -> list[dict[str, Any]]:
    """Merge local sessions for the same project whose padded windows overlap into one task cluster."""
    by_proj: dict[str, list[dict[str, Any]]] = {}
    for s in sessions:
        by_proj.setdefault(s['project_id'], []).append(s)
    clusters: list[dict[str, Any]] = []
    for proj, items in sorted(by_proj.items()):
        items.sort(key=lambda x: x['start'])
        for item in items:
            if clusters and clusters[-1]['project_id'] == proj and item['start'] - pad <= clusters[-1]['end'] + pad:
                cur = clusters[-1]
                cur['end'] = max(cur['end'], item['end'])
                cur['sessions'].append(item)
            else:
                clusters.append({
                    'project_id': proj,
                    'project_label': item['project_label'],
                    'start': item['start'],
                    'end': item['end'],
                    'sessions': [item],
                })
    clusters.sort(key=lambda c: (c['start'], c['project_id']))
    return clusters


def _pair_l1_overhead(
    cluster: dict[str, Any],
    cloud_by_project: dict[str, list[tuple[datetime, dict[str, Any]]]],
    cost_of: Any,
    pad: timedelta,
) -> dict[str, Any]:
    lo = cluster['start'] - pad
    hi = cluster['end'] + pad
    matched = [r for ts, r in cloud_by_project.get(cluster['project_id'], ()) if lo <= ts <= hi]
    l1_tokens = 0
    l1_cost = 0.0
    priced = 0
    unpriced = 0
    incomplete = 0
    l1_sessions: set[tuple[str, str]] = set()
    l1_harnesses: set[str] = set()
    for r in matched:
        l1_tokens += sum(_record_tokens(r).values())
        l1_sessions.add((str(r.get('harness') or ''), str(r.get('session') or '')))
        l1_harnesses.add(str(r.get('harness') or 'unknown'))
        c = cost_of(r)
        if c is None:
            unpriced += 1
        else:
            l1_cost += float(c)
            priced += 1
        if r.get('complete') is False:
            incomplete += 1
    has_cost = priced > 0 or len(matched) == 0
    return {
        'sessions': len(l1_sessions),
        'requests': len(matched),
        'total_tokens': l1_tokens,
        'cost_usd': l1_cost if has_cost else None,
        'cost_complete': unpriced == 0 and incomplete == 0,
        'unpriced_requests': unpriced,
        'harnesses': sorted(l1_harnesses),
    }


def _summarize_cluster(cluster: dict[str, Any], l1: dict[str, Any]) -> dict[str, Any]:
    toks = dict.fromkeys(TOKEN_CLASSES, 0)
    models: set[str] = set()
    harnesses: set[str] = set()
    reqs = 0
    avoided = 0.0
    for s in cluster['sessions']:
        reqs += s['requests']
        avoided += s['avoided_cloud_usd']
        models.update(s['models'])
        harnesses.add(s['harness'])
        for k in TOKEN_CLASSES:
            toks[k] += s['tokens'][k]
    local_total = sum(toks.values())
    l1_cost = l1['cost_usd']
    net_usd = (avoided - l1_cost) if l1_cost is not None else None
    roi = (avoided / l1_cost) if (l1_cost is not None and l1_cost > 0) else None
    return {
        'project_id': cluster['project_id'],
        'project_label': cluster['project_label'],
        'start': cluster['start'].isoformat(),
        'end': cluster['end'].isoformat(),
        'local': {
            'sessions': len(cluster['sessions']),
            'session_ids': [s['session'] for s in cluster['sessions']],
            'requests': reqs,
            'harnesses': sorted(harnesses),
            'models': sorted(models),
            **toks,
            'total_tokens': local_total,
            'cache_hit_rate': _cache_hit_rate(toks['fresh_input'], toks['cache_read']),
            'avoided_cloud_usd': avoided,
        },
        'l1_overhead': l1,
        'net_savings': {
            'usd': net_usd,
            'tokens_avoided': local_total - l1['total_tokens'],
            'roi_ratio': roi,
            'lower_bound': not l1['cost_complete'],
        },
    }


def _build_totals(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    toks = dict.fromkeys(TOKEN_CLASSES, 0)
    local_sessions = local_reqs = 0
    avoided = 0.0
    l1_sessions = l1_reqs = l1_tokens = l1_unpriced = 0
    l1_cost = 0.0
    l1_any_priced = False
    l1_complete = True
    for task in tasks:
        loc = task['local']
        local_sessions += loc['sessions']
        local_reqs += loc['requests']
        avoided += loc['avoided_cloud_usd']
        for k in TOKEN_CLASSES:
            toks[k] += loc[k]
        l1 = task['l1_overhead']
        l1_sessions += l1['sessions']
        l1_reqs += l1['requests']
        l1_tokens += l1['total_tokens']
        l1_unpriced += l1['unpriced_requests']
        if l1['cost_usd'] is not None:
            l1_cost += l1['cost_usd']
            l1_any_priced = True
        l1_complete = l1_complete and l1['cost_complete']
    local_total = sum(toks.values())
    l1_cost_out = l1_cost if (l1_any_priced or l1_reqs == 0) else None
    net_usd = (avoided - l1_cost_out) if l1_cost_out is not None else None
    roi = (avoided / l1_cost_out) if (l1_cost_out is not None and l1_cost_out > 0) else None
    return {
        'tasks': len(tasks),
        'local': {
            'sessions': local_sessions,
            'requests': local_reqs,
            **toks,
            'total_tokens': local_total,
            'cache_hit_rate': _cache_hit_rate(toks['fresh_input'], toks['cache_read']),
            'avoided_cloud_usd': avoided,
        },
        'l1_overhead': {
            'sessions': l1_sessions,
            'requests': l1_reqs,
            'total_tokens': l1_tokens,
            'cost_usd': l1_cost_out,
            'cost_complete': l1_complete,
            'unpriced_requests': l1_unpriced,
        },
        'net_savings': {
            'usd': net_usd,
            'tokens_avoided': local_total - l1_tokens,
            'roi_ratio': roi,
            'lower_bound': not l1_complete,
        },
    }


def build(
    records: list[dict[str, Any]],
    table: dict[str, Any],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    project: str | None = None,
    ref_model: str | None = None,
    pad_minutes: int = DEFAULT_PAD_MINUTES,
    extra_local_providers: list[str] | None = None,
    memo: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    """Compute hybrid L1 + local delegation net savings over `records`."""
    if pad_minutes < 0:
        raise ValueError('--pad-minutes must be >= 0')
    ref_entry = resolve_ref_model(table, ref_model)
    local_set = _local_provider_set(table, extra_local_providers)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})
    pad = timedelta(minutes=pad_minutes)

    local_rows: list[tuple[datetime, dict[str, Any]]] = []
    cloud_by_project: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    for r in records:
        if r.get('id_synthetic'):
            continue
        ts = _parse_ts(r.get('ts'))
        if ts is None:
            continue
        if project is not None and r.get('project_id') != project and r.get('project_label') != project:
            continue
        provider = _canon_provider(r.get('provider'), table).lower()
        if provider in local_set:
            if (start is not None and ts < start) or (end is not None and ts >= end):
                continue
            local_rows.append((ts, r))
        else:
            if (start is not None and ts < start - pad) or (end is not None and ts >= end + pad):
                continue
            proj = str(r.get('project_id') or 'unknown')
            cloud_by_project.setdefault(proj, []).append((ts, r))

    local_sessions = _group_local_sessions(local_rows, ref_entry)
    clusters = _cluster_project_sessions(local_sessions, pad)
    tasks = [
        _summarize_cluster(cluster, _pair_l1_overhead(cluster, cloud_by_project, cost_of, pad))
        for cluster in clusters
    ]
    return {
        'window': {'start': start.isoformat() if start else None, 'end': end.isoformat() if end else None},
        'reference_model': {
            'provider': ref_entry['provider'],
            'model': ref_entry['model'],
            'input_per_m': _rate_for(ref_entry, 'input'),
            'cache_read_per_m': _rate_for(ref_entry, 'cache_read'),
            'output_per_m': _rate_for(ref_entry, 'output'),
        },
        'pad_minutes': pad_minutes,
        'totals': _build_totals(tasks),
        'tasks': tasks,
    }


def _fmt_tok(n: int) -> str:
    if abs(n) >= 1_000_000:
        return f'{n / 1_000_000:.2f}M'
    if abs(n) >= 1_000:
        return f'{n / 1_000:.1f}k'
    return str(n)


def _fmt_usd(value: float | None, lower: bool = False) -> str:
    if value is None:
        return 'n/a'
    prefix = '≥' if lower else ''
    return f'{prefix}${value:,.2f}' if value >= 0 else f'-{prefix}${abs(value):,.2f}'


def render_text(view: dict[str, Any]) -> str:
    """Format a hybrid net-savings view for terminal output."""
    ref = view['reference_model']
    tot = view['totals']
    loc, l1, net = tot['local'], tot['l1_overhead'], tot['net_savings']
    lines = [
        f"Hybrid L1 + local delegation net savings (ref: {ref['provider']}/{ref['model']}, pad: ±{view['pad_minutes']}m)",
    ]
    if not view['tasks']:
        lines.append('  No local-provider sessions found in the selected range.')
        return '\n'.join(lines)
    hit = f"{loc['cache_hit_rate'] * 100:.1f}%" if loc['cache_hit_rate'] is not None else 'n/a'
    roi = f"{net['roi_ratio']:.1f}x" if net['roi_ratio'] is not None else 'n/a'
    lines.extend([
        f"  Gross local work : {_fmt_tok(loc['total_tokens'])} tokens ({loc['sessions']} sessions, cache hit {hit}) -> avoided cloud {_fmt_usd(loc['avoided_cloud_usd'])}",
        f"  L1 cloud overhead: {_fmt_tok(l1['total_tokens'])} tokens ({l1['sessions']} sessions, {l1['requests']} reqs) -> actual L1 cost {_fmt_usd(l1['cost_usd'], not l1['cost_complete'])}",
        f"  Net cloud savings: {_fmt_usd(net['usd'])} (tokens avoided: {_fmt_tok(net['tokens_avoided'])}, ROI: {roi})",
        '',
        '  Paired project windows:',
    ])
    for task in view['tasks']:
        t_loc, t_l1, t_net = task['local'], task['l1_overhead'], task['net_savings']
        t_hit = f"{t_loc['cache_hit_rate'] * 100:.0f}%" if t_loc['cache_hit_rate'] is not None else 'n/a'
        lines.append(
            f"    {task['project_label']} ({task['start'][:16]}..{task['end'][11:16]}): "
            f"local {_fmt_tok(t_loc['total_tokens'])} ({t_hit} cache, avoided {_fmt_usd(t_loc['avoided_cloud_usd'])}) "
            f"- L1 {_fmt_usd(t_l1['cost_usd'], not t_l1['cost_complete'])} ({t_l1['requests']} reqs) "
            f"= net {_fmt_usd(t_net['usd'])}"
        )
    return '\n'.join(lines)
