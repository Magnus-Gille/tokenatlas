"""`tokenatlas usage` (TOKEN-224): one glance at plan meters, the token mix and where the tokens went, for every harness and model.

`build` is pure: records, a price table and the latest quota readings in, one dict out. The CLI and (later) the report panel render it.

Wording rules (docs/quota.md): a meter is the vendor's account-wide counter; the token and cost shares below it are shares of **what
tokenatlas saw** in the selected range, never of the meter. A missing, stale or expired reading is shown as such, never as 0% or 100%.
Tokens are the sum of the four billed kinds (input, cache write, cache read, output); `reasoning` is a subset of output and is not added.
Costs are list prices (USD) and are lower bounds when a request has no price.
"""
from datetime import datetime, timedelta, timezone

from tokenatlas import insights
from tokenatlas.terminal import terminal_safe

KINDS = ('fresh_input', 'cache_write', 'cache_read', 'output')
KIND_LABEL = {'fresh_input': 'input', 'cache_write': 'cache write', 'cache_read': 'cache read', 'output': 'output'}
WINDOW_LABEL = {300: '5h', 10080: '7d'}
STALE_AFTER = timedelta(minutes=30)  # as in docs/quota.md: older readings are labelled as the last known value


def _t(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value


def _share(part, whole):
    return None if not whole else part / whole


def meters(rows, now):
    """Quota rows (quota_status.collect) as meters. state: `current`, `last_known` (reading older than 30 minutes),
    `awaiting` (its reset has passed: no new reading yet) or `unknown` (no percentage)."""
    out = []
    for row in rows or ():
        used, resets, seen = row.get('used_percent'), row.get('resets_at'), row.get('observed_at')
        resets_t, seen_t = (_t(resets) if resets else None), (_t(seen) if seen else None)
        if used is None:
            state = 'unknown'
        elif resets_t is not None and resets_t <= now:
            state = 'awaiting'
        elif seen_t is None or now - seen_t > STALE_AFTER:
            state = 'last_known'
        else:
            state = 'current'
        out.append(dict(harness=row['harness'], account=row.get('account'), plan_type=row.get('plan_type'), minutes=row['minutes'],
                        window=WINDOW_LABEL.get(row['minutes'], f"{row['minutes']}m"),
                        # an expired reading is not the current value: kept only as last_used_percent
                        used_percent=None if state == 'awaiting' else used, last_used_percent=used if state == 'awaiting' else None,
                        remaining_percent=None if used is None or state == 'awaiting' else max(0, 100 - used), resets_at=resets, observed_at=seen, state=state))
    return out


def build(records, table, quota_rows=(), start=None, end=None, now=None, memo=None):
    """The usage view of `records` (already filtered to the range) with `quota_rows` as meters."""
    now = now or datetime.now(timezone.utc)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})
    kinds = dict.fromkeys(KINDS, 0)
    groups = {}
    cost, unpriced, incomplete, synthetic = 0.0, 0, 0, 0
    for r in records:
        tokens = r.get('tokens') or {}
        group = groups.setdefault((r['harness'], r.get('provider'), r.get('model') or 'unknown'),
                                  dict(harness=r['harness'], provider=r.get('provider'), model=r.get('model') or 'unknown', requests=0,
                                       tokens=dict.fromkeys(KINDS, 0), cost=0.0, unpriced_requests=0))
        group['requests'] += 1
        for kind in KINDS:
            n = tokens.get(kind) or 0
            kinds[kind] += n
            group['tokens'][kind] += n
        c = cost_of(r)
        if c is None:
            group['unpriced_requests'] += 1
            unpriced += 1
        else:
            group['cost'] += c
            cost += c
        incomplete += r.get('complete') is False
        synthetic += bool(r.get('id_synthetic'))
    total = sum(kinds.values())
    rows = []
    for g in groups.values():
        g['total_tokens'] = sum(g['tokens'].values())
        g['cost_complete'] = g['unpriced_requests'] == 0
        g['token_share'] = _share(g['total_tokens'], total)
        g['cost_share'] = _share(g['cost'], cost)
        rows.append(g)
    rows.sort(key=lambda g: (-g['total_tokens'], g['harness'], g['model']))
    by_harness = {}
    for g in rows:
        h = by_harness.setdefault(g['harness'], dict(harness=g['harness'], requests=0, total_tokens=0, cost=0.0, unpriced_requests=0))
        h['requests'] += g['requests']
        h['total_tokens'] += g['total_tokens']
        h['cost'] += g['cost']
        h['unpriced_requests'] += g['unpriced_requests']
    for h in by_harness.values():
        h['token_share'] = _share(h['total_tokens'], total)
        h['cost_share'] = _share(h['cost'], cost)
        h['cost_complete'] = h['unpriced_requests'] == 0
    return dict(
        window=dict(start=start.isoformat() if start else None, end=end.isoformat() if end else None, now=now.isoformat()),
        meters=meters(quota_rows, now),
        totals=dict(requests=len(records), total_tokens=total, tokens=kinds, token_shares={k: _share(v, total) for k, v in kinds.items()},
                    cost=cost, cost_complete=unpriced == 0, unpriced_requests=unpriced, incomplete_requests=incomplete,
                    synthetic_identity_requests=synthetic),
        harnesses=sorted(by_harness.values(), key=lambda h: (-h['total_tokens'], h['harness'])),
        models=rows,
        notes=['Meters are the vendor\'s account-wide counters (every device, chat and cloud use); the shares are shares of what tokenatlas saw in this range.',
               'Costs are list prices, not what was paid; "≥" marks a lower bound because some requests have no price.'])


def compact(n):
    n = int(n)
    for limit, suffix in ((10**9, 'B'), (10**6, 'M'), (10**3, 'K')):
        if n >= limit:
            v = n / limit
            return f'{v:.1f}{suffix}' if v < 100 else f'{v:.0f}{suffix}'
    return str(n)


def _money(c, complete):
    return ('' if complete else '≥') + f'${c:,.2f}'


def _pct(x):
    return '–' if x is None else f'{x * 100:.0f}%'


def bar(fraction, width=20):
    filled = max(0, min(width, round((fraction or 0) * width)))
    return '█' * filled + '░' * (width - filled)


def _local(value, tz):
    return _t(value).astimezone(tz).strftime('%a %H:%M') if value else '–'


def _in(value, now):
    seconds = int((_t(value) - now).total_seconds())
    if seconds <= 0:
        return 'passed'
    hours, minutes = divmod(seconds // 60, 60)
    days, hours = divmod(hours, 24)
    return f'in {days}d {hours}h' if days else f'in {hours}h {minutes:02d}m' if hours else f'in {minutes}m'


STATE_NOTE = {'last_known': ' (last known)', 'awaiting': ' (awaiting a new reading)', 'unknown': ' (no reading)'}


def local_zone():
    """This machine's zone as an IANA ZoneInfo where it can be found (TZ, /etc/localtime), else today's fixed offset (no DST rules)."""
    import os
    from zoneinfo import ZoneInfo
    names = [os.environ.get('TZ', '').lstrip(':')]
    try:
        names.append(os.path.realpath('/etc/localtime').partition('zoneinfo/')[2])
    except OSError:
        pass
    for name in names:
        if name:
            try:
                return ZoneInfo(name)
            except Exception:
                continue
    return datetime.now().astimezone().tzinfo


def _day(value, tz):
    return _t(value).astimezone(tz).strftime('%Y-%m-%d')


def render_text(result, tz=None):
    now = _t(result['window']['now'])
    tz = tz or local_zone()
    out = []
    w = result['window']
    out.append('Usage' + (f" {_day(w['start'], tz)}" if w['start'] else '') + (f" to {_day(w['end'], tz)}" if w['end'] else ''))
    out.append('')
    out.append('Plan limits (account-wide; what the vendor counts)')
    if not result['meters']:
        out.append('  no readings yet (Claude: tokenatlas statusline records them; Codex: written in every rollout)')
    for m in result['meters']:
        who = m['harness'] + (f" {terminal_safe(m['plan_type'])}" if m['plan_type'] else '') + (f" · {terminal_safe(m['account'])}" if m['account'] else '')
        label = f"{who} {m['window']}"
        if m['used_percent'] is None:
            out.append(f'  {label:<24} {"░" * 20}   –   {STATE_NOTE["awaiting" if m["state"] == "awaiting" else "unknown"].strip()}')
            continue
        reset = f"resets {_local(m['resets_at'], tz)} ({_in(m['resets_at'], now)})" if m['resets_at'] and m['state'] != 'awaiting' else ''
        out.append(f"  {label:<24} {bar(m['used_percent'] / 100)} {m['used_percent']:>3.0f}%  {reset}{STATE_NOTE.get(m['state'], '')}")
    t = result['totals']
    out.append('')
    out.append(f"Tokens seen by tokenatlas: {compact(t['total_tokens'])} in {t['requests']:,} requests · list price {_money(t['cost'], t['cost_complete'])}")
    if t['total_tokens']:
        out.append('  ' + '  '.join(f"{s} {KIND_LABEL[k]} {compact(t['tokens'][k])} ({_pct(t['token_shares'][k])})" for k, s in zip(KINDS, '▏▒▓█')))
        out.append('  ' + ''.join(s * max(0, round((t['token_shares'][k] or 0) * 40)) for k, s in zip(KINDS, '▏▒▓█')))
    out.append('')
    out.append(f"{'Harness · model':<40} {'Tokens':>8} {'Share':>6} {'List price':>12} {'Cost share':>10}")
    for h in result['harnesses']:
        out.append(f"{h['harness']:<40} {compact(h['total_tokens']):>8} {_pct(h['token_share']):>6} {_money(h['cost'], h['cost_complete']):>12} {_pct(h['cost_share']):>10}")
        for g in (g for g in result['models'] if g['harness'] == h['harness']):
            name = '  ' + terminal_safe(g['model'])
            out.append(f"{name[:40]:<40} {compact(g['total_tokens']):>8} {_pct(g['token_share']):>6} {_money(g['cost'], g['cost_complete']):>12} {_pct(g['cost_share']):>10}")
    out.append('')
    out.extend(result['notes'])
    return '\n'.join(out)
