"""Historical 5-hour and weekly plan quota windows across harnesses (TOKEN-242).

Reconstructs distinct observed 5-hour (300m) and weekly (10080m) quota windows from:
- Codex rollout ``quota.windows`` readings (and quota-only events)
- Claude statusline sidecar (``claude-quota.jsonl``) and rejected 429 limit events
- Antigravity 429 ``ResourceExhausted`` limit events (``gemini`` / ``third_party``)

Every token count, cache-read share, and list-price USD breakdown reflects only what
TokenAtlas observed in local logs during the window span; account-wide usage on other
devices, web chat, or cloud tasks is never guessed.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from tokenatlas import harnesses, insights, plan_metadata, prompts, quota_status, usage_profiles
from tokenatlas.terminal import terminal_safe

KINDS = ('fresh_input', 'cache_write', 'cache_read', 'output')
FIVE_HOURS = 300
WEEK = 10080
WINDOWS = frozenset((FIVE_HOURS, WEEK))
WINDOW_NAME = {FIVE_HOURS: '5h', WEEK: '7d'}
_CLAUDE_SIDECAR_KEYS = (('five_hour', FIVE_HOURS), ('seven_day', WEEK))


def _time(value):
    return quota_status._time(value)


def _round_minute(dt: datetime) -> datetime:
    """Round an aware datetime to the nearest UTC minute so jittered reset timestamps merge."""
    utc = dt.astimezone(timezone.utc)
    secs = utc.second + utc.microsecond / 1_000_000.0
    base = utc.replace(second=0, microsecond=0)
    return base + timedelta(minutes=1) if secs >= 30.0 else base


def _share(part, whole):
    return None if not whole else part / whole


def _antigravity_bucket(provider, limit_id=None):
    if isinstance(limit_id, str) and limit_id.strip() and limit_id != 'antigravity':
        return limit_id.strip()
    if provider == 'google':
        return 'gemini'
    if provider in ('anthropic', 'openai'):
        return 'third_party'
    return None


def _antigravity_window_minutes(quota, observed: datetime, resets_dt: datetime | None) -> int:
    reached = str(quota.get('reached') or '').lower()
    if reached in ('weekly', 'seven_day'):
        return WEEK
    if resets_dt is not None and (resets_dt - observed).total_seconds() > 6 * 3600:
        return WEEK
    return FIVE_HOURS


def _feature_of(record: dict) -> str:
    model = str(record.get('model') or '').lower()
    agent = str(record.get('agent') or '').lower()
    origin = str(record.get('origin') or '').lower()
    kind = str(record.get('thread_kind') or '').lower()
    if model == 'codex-auto-review' or 'review' in agent or 'review' in origin or kind == 'code_review':
        return 'code_review'
    if kind == 'subagent' or record.get('parent_session'):
        return 'subagents'
    return 'main'


def _extract_readings(records, quota_events, claude_sidecar, now: datetime):
    """Yield normalized window readings from records, quota_events, and optional Claude sidecar."""
    readings = []

    def add_from_items(items):
        for item in items or ():
            if not isinstance(item, dict):
                continue
            harness = item.get('harness')
            if harness not in harnesses.plan_meter_names():
                continue
            observed = _time(item.get('ts'))
            if observed is None or observed > now:
                continue
            quota = item.get('quota')
            if not isinstance(quota, dict):
                continue
            account, plan = quota_status._scope(harness, quota, item)
            if harness == 'antigravity' and account is None:
                account = _antigravity_bucket(item.get('provider'), quota.get('limit_id'))
            status = quota.get('status')
            reached = quota.get('reached')
            reached_limit = bool(reached) and 'credits' not in str(reached).lower()
            raw_windows = quota.get('windows')
            emitted = 0
            if isinstance(raw_windows, (list, tuple)):
                for w in raw_windows:
                    if not isinstance(w, dict):
                        continue
                    minutes = w.get('minutes')
                    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes not in WINDOWS:
                        continue
                    used = quota_status._percent(w.get('used_percent'))
                    resets_iso = quota_status._utc_iso(w.get('resets_at'))
                    resets_dt = _time(resets_iso) if resets_iso else None
                    is_rejected = status == 'rejected' or (reached_limit and used is not None and used >= 100)
                    readings.append(dict(
                        harness=harness, account=account, plan_type=plan, minutes=minutes,
                        used_percent=used, resets_dt=resets_dt, resets_at=resets_iso,
                        observed=observed, rejected=is_rejected,
                    ))
                    emitted += 1
            if emitted == 0 and status == 'rejected' and harness in ('claude', 'antigravity'):
                resets_iso = quota_status._utc_iso(quota.get('resets_at'))
                resets_dt = _time(resets_iso) if resets_iso else None
                if harness == 'claude':
                    r_text = str(reached or '').lower()
                    if r_text == 'seven_day':
                        minutes = WEEK
                    elif r_text == 'five_hour':
                        minutes = FIVE_HOURS
                    elif resets_dt is not None and (resets_dt - observed).total_seconds() > 6 * 3600:
                        minutes = WEEK
                    else:
                        minutes = FIVE_HOURS
                else:
                    minutes = _antigravity_window_minutes(quota, observed, resets_dt)
                readings.append(dict(
                    harness=harness, account=account, plan_type=plan, minutes=minutes,
                    used_percent=100.0, resets_dt=resets_dt, resets_at=resets_iso,
                    observed=observed, rejected=True,
                ))

    add_from_items(records)
    add_from_items(quota_events)

    if claude_sidecar:
        try:
            stream = Path(claude_sidecar).open(encoding='utf-8', errors='replace')
        except (OSError, TypeError, ValueError):
            stream = None
        if stream is not None:
            with stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if not isinstance(row, dict):
                        continue
                    observed = _time(row.get('ts'))
                    if observed is None or observed > now:
                        continue
                    for name, minutes in _CLAUDE_SIDECAR_KEYS:
                        w = row.get(name)
                        if not isinstance(w, dict):
                            continue
                        used = quota_status._percent(w.get('used_percent'))
                        resets_iso = quota_status._utc_iso(w.get('resets_at'))
                        resets_dt = _time(resets_iso) if resets_iso else None
                        readings.append(dict(
                            harness='claude', account=None, plan_type=None, minutes=minutes,
                            used_percent=used, resets_dt=resets_dt, resets_at=resets_iso,
                            observed=observed, rejected=False,
                        ))
    return readings


def _record_matches_window(r: dict, harness: str, account, plan_type) -> bool:
    if r.get('harness') != harness:
        return False
    if harness == 'antigravity' and account in ('gemini', 'third_party'):
        provider = r.get('provider')
        if account == 'gemini' and provider != 'google':
            return False
        if account == 'third_party' and provider == 'google':
            return False
    if plan_type is not None:
        r_plan = plan_metadata.plan_of(r)
        if r_plan is not None and r_plan != plan_type:
            return False
    if account is not None and harness != 'antigravity':
        r_quota = r.get('quota') if isinstance(r.get('quota'), dict) else None
        r_limit = r_quota.get('limit_id') if r_quota else None
        if isinstance(r_limit, str) and r_limit.strip() and r_limit != harness and r_limit != account:
            return False
    return True


def _plans_compatible(a, b) -> bool:
    return a is None or b is None or a == b


def _merge_plan(a, b):
    return a if a is not None else b


_RESET_JITTER = timedelta(seconds=90)


def _cluster_readings(readings):
    """Group readings into unique windows:
    - Readings with `resets_dt` are sorted by `resets_dt` per `(harness, account, minutes)` and clustered
      when consecutive reset times are within <= 90s and plan types are compatible (None merges with non-None).
    - Readings without `resets_dt` attach to any existing compatible window covering `observed`, else merge
      into an existing compatible reset-less cluster within `minutes` of its first observation.
    """
    by_scope = {}
    for item in readings:
        by_scope.setdefault((item['harness'], item['account'], item['minutes']), []).append(item)

    slots = []
    for (harness, account, minutes), items in by_scope.items():
        with_reset = sorted((x for x in items if x['resets_dt'] is not None), key=lambda x: (x['resets_dt'], x['observed']))
        without_reset = sorted((x for x in items if x['resets_dt'] is None), key=lambda x: x['observed'])

        scoped_slots = []
        for item in with_reset:
            matched = None
            for slot in reversed(scoped_slots):
                if (item['resets_dt'] - slot['last_reset_dt']) > _RESET_JITTER:
                    break
                if _plans_compatible(slot['plan_type'], item['plan_type']):
                    matched = slot
                    break
            if matched is None:
                scoped_slots.append(dict(
                    harness=harness,
                    account=account,
                    plan_type=item['plan_type'],
                    minutes=minutes,
                    last_reset_dt=item['resets_dt'],
                    resets_dt=item['resets_dt'],
                    resets_at=item['resets_at'],
                    first_observed=item['observed'],
                    observed_dt=item['observed'],
                    peak_used_percent=item['used_percent'],
                    rejected=item['rejected'],
                ))
            else:
                matched['plan_type'] = _merge_plan(matched['plan_type'], item['plan_type'])
                matched['last_reset_dt'] = max(matched['last_reset_dt'], item['resets_dt'])
                if item['observed'] >= matched['observed_dt']:
                    matched['observed_dt'] = item['observed']
                    matched['resets_dt'] = item['resets_dt']
                    matched['resets_at'] = item['resets_at']
                if item['observed'] < matched['first_observed']:
                    matched['first_observed'] = item['observed']
                if item['used_percent'] is not None:
                    if matched['peak_used_percent'] is None or item['used_percent'] > matched['peak_used_percent']:
                        matched['peak_used_percent'] = item['used_percent']
                matched['rejected'] = matched['rejected'] or item['rejected']

        span = timedelta(minutes=minutes)
        resetless_slots = []
        for item in without_reset:
            obs = item['observed']
            matched = None
            for slot in reversed(scoped_slots):
                if not _plans_compatible(slot['plan_type'], item['plan_type']):
                    continue
                end_dt = slot['resets_dt']
                start_dt = end_dt - span
                if start_dt <= obs <= end_dt:
                    matched = slot
                    break
            if matched is None:
                for slot in reversed(resetless_slots):
                    if not _plans_compatible(slot['plan_type'], item['plan_type']):
                        continue
                    if obs - slot['first_observed'] <= span:
                        matched = slot
                        break
            if matched is None:
                resetless_slots.append(dict(
                    harness=harness,
                    account=account,
                    plan_type=item['plan_type'],
                    minutes=minutes,
                    last_reset_dt=None,
                    resets_dt=None,
                    resets_at=None,
                    first_observed=obs,
                    observed_dt=obs,
                    peak_used_percent=item['used_percent'],
                    rejected=item['rejected'],
                ))
            else:
                matched['plan_type'] = _merge_plan(matched['plan_type'], item['plan_type'])
                if obs >= matched['observed_dt']:
                    matched['observed_dt'] = obs
                if obs < matched['first_observed']:
                    matched['first_observed'] = obs
                if item['used_percent'] is not None:
                    if matched['peak_used_percent'] is None or item['used_percent'] > matched['peak_used_percent']:
                        matched['peak_used_percent'] = item['used_percent']
                matched['rejected'] = matched['rejected'] or item['rejected']

        slots.extend(scoped_slots)
        slots.extend(resetless_slots)
    return slots


def build_window_history(
    records,
    quota_events=(),
    *,
    table,
    assigned=None,
    claude_sidecar=None,
    tz=None,
    limit_5h=20,
    limit_7d=12,
    memo=None,
    now=None,
    since=None,
) -> dict:
    """Reconstruct distinct historical 5-hour and weekly quota windows with observed activity."""
    now_dt = _time(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    since_dt = _time(since) if since is not None else None
    records_list = list(records or ())
    if assigned is None:
        assigned_list = prompts.assign_prompts(records_list) if records_list else []
    else:
        assigned_list = list(assigned)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})

    readings = _extract_readings(records_list, quota_events, claude_sidecar, now_dt)
    slots = _cluster_readings(readings)

    five_candidates = []
    week_candidates = []
    for slot in slots:
        end_dt = slot['resets_dt'] if slot['resets_dt'] is not None else slot['observed_dt']
        if since_dt is not None and max(end_dt, slot['observed_dt']) < since_dt:
            continue
        pair = (end_dt, slot)
        if slot['minutes'] == FIVE_HOURS:
            five_candidates.append(pair)
        else:
            week_candidates.append(pair)

    def cand_sort_key(pair):
        end_dt, s = pair
        return (-end_dt.timestamp(), s['harness'], s['account'] or '', s['plan_type'] or '')

    kept_five = sorted(five_candidates, key=cand_sort_key)[:limit_5h]
    kept_week = sorted(week_candidates, key=cand_sort_key)[:limit_7d]
    kept_all = [*kept_five, *kept_week]

    parsed_records = []
    if kept_all:
        for r, a in zip(records_list, assigned_list):
            if not isinstance(r, dict) or r.get('id_synthetic'):
                continue
            ts = _time(r.get('ts'))
            if ts is None:
                continue
            parsed_records.append((ts, r, a))
        parsed_records.sort(key=lambda item: item[0])
    record_times = [item[0] for item in parsed_records]

    def build_entry(end_dt, slot):
        minutes = slot['minutes']
        start_dt = end_dt - timedelta(minutes=minutes)
        if slot['rejected']:
            status = 'rejected_hit'
        elif slot['resets_dt'] is not None and slot['resets_dt'] > now_dt:
            status = 'active'
        else:
            status = 'completed'

        requests_n = 0
        total_tokens = 0
        cache_read = 0
        incomplete = 0
        cost_sum = 0.0
        priced = 0
        unpriced = 0

        features = {
            name: dict(requests=0, total_tokens=0, cost=0.0, priced=0, unpriced=0, incomplete=0)
            for name in ('main', 'subagents', 'code_review')
        }
        surfaces = {}
        threads = {}

        lo = bisect_left(record_times, start_dt)
        hi = bisect_right(record_times, end_dt)
        for ts, r, a in parsed_records[lo:hi]:
            if not _record_matches_window(r, slot['harness'], slot['account'], slot['plan_type']):
                continue
            toks = r.get('tokens') or {}
            n = sum(toks.get(k) or 0 for k in KINDS)
            cr = toks.get('cache_read') or 0
            c = cost_of(r)
            is_inc = r.get('complete') is False

            requests_n += 1
            total_tokens += n
            cache_read += cr
            incomplete += is_inc
            if c is None:
                unpriced += 1
            else:
                cost_sum += c
                priced += 1

            feat = features[_feature_of(r)]
            feat['requests'] += 1
            feat['total_tokens'] += n
            feat['incomplete'] += is_inc
            if c is None:
                feat['unpriced'] += 1
            else:
                feat['cost'] += c
                feat['priced'] += 1

            surf_key = usage_profiles.client_key(r['harness'], r.get('origin'))
            surf = surfaces.setdefault(surf_key, dict(requests=0, total_tokens=0, cost=0.0, priced=0, unpriced=0, incomplete=0))
            surf['requests'] += 1
            surf['total_tokens'] += n
            surf['incomplete'] += is_inc
            if c is None:
                surf['unpriced'] += 1
            else:
                surf['cost'] += c
                surf['priced'] += 1

            if a is not None:
                t_key = (a[0], a[1])
            else:
                t_key = (r['harness'], r.get('parent_session') or r.get('session') or 'unknown')
            thr = threads.setdefault(t_key, dict(
                harness=t_key[0], session=t_key[1], project=None, project_id=None,
                requests=0, total_tokens=0, cost=0.0, priced=0, unpriced=0, incomplete=0,
            ))
            thr['requests'] += 1
            thr['total_tokens'] += n
            thr['incomplete'] += is_inc
            if c is None:
                thr['unpriced'] += 1
            else:
                thr['cost'] += c
                thr['priced'] += 1
            if thr['project'] is None and r.get('thread_kind') != 'subagent':
                thr['project'] = r.get('project_label') or r.get('project_id')
                thr['project_id'] = r.get('project_id')

        def finalize_bucket(g):
            has_cost = g['priced'] > 0
            return dict(
                requests=g['requests'],
                total_tokens=g['total_tokens'],
                token_share=_share(g['total_tokens'], total_tokens),
                cost=g['cost'] if has_cost else (0.0 if g['requests'] == 0 else None),
                cost_complete=g['unpriced'] == 0 and g['incomplete'] == 0,
            )

        by_feature = {name: finalize_bucket(g) for name, g in features.items()}
        by_surface = {
            k: finalize_bucket(g)
            for k, g in sorted(surfaces.items(), key=lambda kv: (-kv[1]['total_tokens'], kv[0]))
        }
        top_threads = []
        for thr in sorted(threads.values(), key=lambda g: (-g['total_tokens'], str(g['session'])))[:3]:
            top_threads.append(dict(
                harness=thr['harness'],
                session=thr['session'],
                project=thr['project'],
                project_id=thr['project_id'],
                requests=thr['requests'],
                total_tokens=thr['total_tokens'],
                token_share=_share(thr['total_tokens'], total_tokens),
                cost=thr['cost'] if thr['priced'] > 0 else None,
                cost_complete=thr['unpriced'] == 0 and thr['incomplete'] == 0,
            ))

        return dict(
            harness=slot['harness'],
            account=slot['account'],
            plan_type=slot['plan_type'],
            window=WINDOW_NAME[minutes],
            minutes=minutes,
            window_start=start_dt.isoformat(),
            resets_at=slot['resets_at'],
            observed_at=slot['observed_dt'].isoformat(),
            peak_used_percent=slot['peak_used_percent'],
            status=status,
            requests=requests_n,
            total_tokens=total_tokens,
            tokens_complete=incomplete == 0,
            cache_read_share=_share(cache_read, total_tokens),
            cost=cost_sum if priced > 0 else None,
            cost_complete=unpriced == 0 and incomplete == 0,
            by_feature=by_feature,
            by_surface=by_surface,
            top_threads=top_threads,
        )

    five_hour_rows = [build_entry(end_dt, slot) for end_dt, slot in kept_five]
    weekly_rows = [build_entry(end_dt, slot) for end_dt, slot in kept_week]
    _annotate_unlogged_gaps(five_hour_rows)
    _annotate_unlogged_gaps(weekly_rows)

    notes = [
        'Window percentages come from provider readings and limit rejections; token and USD breakdowns count only requests TokenAtlas observed locally during each window.',
        'Costs are API-equivalent list prices, not subscription charges; "≥" marks lower bounds where requests lack a price or complete counters.',
    ]
    return dict(five_hour=five_hour_rows, weekly=weekly_rows, notes=notes)


def _annotate_unlogged_gaps(rows):
    """Flag rejected_hit windows whose locally logged cost is below 25% of the median full-window cost
    for the same (harness, minutes, plan_type) (or (harness, minutes) when plan_type is None),
    given >= 2 full windows with positive cost."""
    def _gap_key(w):
        plan = w.get('plan_type')
        return (w['harness'], w['minutes'], plan) if plan is not None else (w['harness'], w['minutes'])

    full_costs: dict[tuple, list[float]] = {}
    for w in rows:
        is_full = w.get('status') == 'rejected_hit' or (
            w.get('peak_used_percent') is not None and w['peak_used_percent'] >= 100
        )
        cost = w.get('cost')
        if is_full and isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
            full_costs.setdefault(_gap_key(w), []).append(float(cost))
    for w in rows:
        if w.get('status') != 'rejected_hit':
            continue
        samples = full_costs.get(_gap_key(w), ())
        if len(samples) < 2:
            continue
        med = float(median(samples))
        cost = w.get('cost')
        local_cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else 0.0
        if med > 0 and local_cost < 0.25 * med:
            w['unlogged_usage_likely'] = True
            w['coverage_note'] = (
                f"Local logs show {_money(cost, w.get('cost_complete', True))} vs median "
                f"${med:,.2f} across {len(samples)} full {w['window']} windows; most of the quota "
                "was likely consumed on an unlogged surface (cloud/web/remote)."
            )


def enrich_titles(view, records, assigned=None, local=frozenset(), memo=None):
    """Opt-in (`quota history --titles`): attach live-read thread titles to each window's top_threads.
    Read-only from local logs in `local`; never persisted. Cloud/remote sessions stay None."""
    from tokenatlas import provenance, turn_context
    records_list = list(records or ())
    assigned_list = prompts.assign_prompts(records_list) if assigned is None else list(assigned)
    local_set = frozenset(local or ())
    memo = {} if memo is None else memo
    if 'session_sources' not in memo:
        ss: dict[tuple[str, str], set[str]] = {}
        for r, a in zip(records_list, assigned_list):
            if a and a[3] == 'own' and not r.get('id_synthetic'):
                locs = [x for x in provenance.local_sources(r.get('sources')) if x in local_set]
                if locs:
                    ss.setdefault((a[0], a[1]), set()).update(locs)
        memo['session_sources'] = ss
    ss = memo['session_sources']
    with turn_context.reading_once():
        for section in ('five_hour', 'weekly'):
            for w in (view or {}).get(section) or ():
                for t in w.get('top_threads') or ():
                    key = (t.get('harness'), t.get('session'))
                    sources = ss.get(key)
                    if not sources:
                        t['title'] = None
                        t['title_source'] = None
                        continue
                    tkey = ('__session_title__', key[0], key[1], tuple(sorted(sources)))
                    if tkey not in memo:
                        memo[tkey] = turn_context.session_title(key[0], sorted(sources), key[1])
                    t['title'], t['title_source'] = memo[tkey]
    return view


_PUBLIC_ACCOUNTS = frozenset(('gemini', 'third_party'))


def redact(view, *, shared=False, account_alias=None, plan_alias=None, project_alias=None, session_alias=None):
    """Apply the report's privacy alias boundary to window history rows."""
    if not isinstance(view, dict):
        return view
    if not shared:
        return dict(
            five_hour=[dict(w, top_threads=[dict(t) for t in w.get('top_threads') or ()]) for w in view.get('five_hour') or ()],
            weekly=[dict(w, top_threads=[dict(t) for t in w.get('top_threads') or ()]) for w in view.get('weekly') or ()],
            notes=list(view.get('notes') or ()),
        )
    if account_alias is None or plan_alias is None:
        raise ValueError('shared quota history requires account and plan alias callbacks')

    def clean_row(w):
        row = dict(w)
        if row.get('account') is not None and row['account'] not in _PUBLIC_ACCOUNTS:
            row['account'] = account_alias(row['account'])
        if row.get('plan_type') is not None:
            row['plan_type'] = plan_alias(row['plan_type'])
        clean_threads = []
        for t in row.get('top_threads') or ():
            ct = dict(t)
            ct.pop('title', None)
            ct.pop('title_source', None)
            proj_key = ct.pop('project_id', None) or ct.get('project')
            ct['session'] = session_alias(ct['harness'], ct['session']) if session_alias is not None and ct.get('session') is not None else None
            ct['project'] = project_alias(proj_key) if project_alias is not None and proj_key is not None else None
            clean_threads.append(ct)
        row['top_threads'] = clean_threads
        return row

    return dict(
        five_hour=[clean_row(w) for w in view.get('five_hour') or ()],
        weekly=[clean_row(w) for w in view.get('weekly') or ()],
        notes=list(view.get('notes') or ()),
    )


def _compact(n):
    n = int(n)
    for limit, suffix in ((10**9, 'B'), (10**6, 'M'), (10**3, 'K')):
        if n >= limit:
            v = n / limit
            return f'{v:.1f}{suffix}' if v < 100 else f'{v:.0f}{suffix}'
    return str(n)


def _money(c, complete):
    return 'n/a' if c is None else ('' if complete else '≥') + f'${c:,.2f}'


def _pct(x):
    return '–' if x is None else f'{x * 100:.0f}%'


def _fmt_dt(value, tz):
    if not value:
        return '–'
    dt = _time(value)
    if dt is None:
        return '–'
    return dt.astimezone(tz).strftime('%Y-%m-%d %H:%M')


def render_window_history_text(view, tz=None) -> list[str]:
    """Render 5-hour and weekly quota window history tables for terminal output."""
    out = ['', 'Plan usage window history']
    five = (view or {}).get('five_hour') or []
    week = (view or {}).get('weekly') or []
    if not five and not week:
        return out + ['  no historical quota windows recorded yet']

    def render_section(title, rows):
        if not rows:
            return []
        lines = [
            '',
            f'  {title}',
            f"  {'Harness · scope':<28} {'Reset':<16} {'Peak':>5} {'Status':<12} {'Req':>5} {'Tokens':>8} {'Cache':>6} {'List price':>11}",
        ]
        for w in rows:
            scope_parts = [w['harness']]
            if w.get('plan_type'):
                scope_parts.append(terminal_safe(str(w['plan_type'])))
            if w.get('account'):
                scope_parts.append(terminal_safe(str(w['account'])))
            scope = ' · '.join(scope_parts)
            peak = '–' if w.get('peak_used_percent') is None else f"{w['peak_used_percent']:>4.0f}%"
            tok = ('' if w.get('tokens_complete', True) else '≥') + _compact(w['total_tokens'])
            reset_str = _fmt_dt(w.get('resets_at') or w.get('observed_at'), tz)
            lines.append(
                f"  {scope[:28]:<28} {reset_str:<16} {peak:>5} {w['status']:<12} {w['requests']:>5,} {tok:>8} {_pct(w.get('cache_read_share')):>6} {_money(w.get('cost'), w.get('cost_complete')):>11}"
            )
            feat = w.get('by_feature') or {}
            feat_bits = [
                f"{k} {_compact(v['total_tokens'])}"
                for k in ('main', 'subagents', 'code_review')
                if (v := feat.get(k)) and v.get('requests')
            ]
            surf_bits = [
                f"{k} {_compact(v['total_tokens'])}"
                for k, v in (w.get('by_surface') or {}).items()
                if v.get('requests')
            ]
            if feat_bits or surf_bits:
                detail = []
                if feat_bits:
                    detail.append('features: ' + ', '.join(feat_bits))
                if surf_bits:
                    detail.append('surfaces: ' + ', '.join(surf_bits[:4]))
                lines.append('    ' + ' · '.join(detail))
            if w.get('coverage_note'):
                lines.append('    note: ' + terminal_safe(str(w['coverage_note'])))
            titled = [
                f"{terminal_safe(t['title'])[:48] + ('…' if len(t['title']) > 48 else '')} ({_compact(t['total_tokens'])})"
                for t in (w.get('top_threads') or ())
                if isinstance(t.get('title'), str) and t['title'].strip()
            ]
            if titled:
                lines.append('    threads: ' + ' · '.join(titled))
        return lines

    out.extend(render_section('5-hour limits', five))
    out.extend(render_section('Weekly limits', week))
    return out
