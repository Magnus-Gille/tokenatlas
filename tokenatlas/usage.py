"""`tokenatlas usage` (TOKEN-224): one glance at plan meters, the token mix and where the tokens went, for every harness and model.

`build` is pure: records, a price table and the latest quota readings in, one dict out. The CLI and (later) the report panel render it.

Wording rules (docs/quota.md): a meter is the vendor's account-wide counter; the token and cost shares below it are shares of **what
tokenatlas saw** in the selected range, never of the meter. A missing, stale or expired reading is shown as such, never as 0% or 100%.
Tokens are the sum of the four billed kinds (input, cache write, cache read, output); `reasoning` is a subset of output and is not added.
Costs are list prices (USD) and are lower bounds when a request has no price.
"""
from datetime import datetime, timedelta, timezone

from tokenatlas import harnesses, insights, pricing, quota_status, usage_profiles, window as window_mod
from tokenatlas.terminal import terminal_safe

KINDS = ('fresh_input', 'cache_write', 'cache_read', 'output')
KIND_LABEL = {'fresh_input': 'input', 'cache_write': 'cache write', 'cache_read': 'cache read', 'output': 'output'}
WINDOW_LABEL = {300: '5h', 10080: '7d'}
STALE_AFTER = timedelta(minutes=30)  # as in docs/quota.md: older readings are labelled as the last known value
STALE_SCOPE_AFTER = timedelta(days=7)  # expired awaiting scopes older than this move to stale_meters when a newer scope exists for the harness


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
        minutes = row.get('minutes')
        expired_without_reset = (
            resets_t is None
            and used is not None
            and used >= 100
            and seen_t is not None
            and isinstance(minutes, int)
            and not isinstance(minutes, bool)
            and seen_t + timedelta(minutes=minutes) <= now
        )
        if used is None:
            state = 'unknown'
        elif (resets_t is not None and resets_t <= now) or expired_without_reset:
            state = 'awaiting'
        elif seen_t is None or now - seen_t > STALE_AFTER:
            state = 'last_known'
        else:
            state = 'current'
        out.append(dict(harness=row['harness'], account=row.get('account'), plan_type=row.get('plan_type'), plan_source=row.get('plan_source'), inferred_account=row.get('inferred_account'), minutes=row['minutes'],
                        window=WINDOW_LABEL.get(row['minutes'], f"{row['minutes']}m"),
                        # an expired reading is not the current value: kept only as last_used_percent
                        used_percent=None if state == 'awaiting' else used, last_used_percent=used if state == 'awaiting' else None,
                        remaining_percent=None if used is None or state == 'awaiting' else max(0, 100 - used), resets_at=resets, observed_at=seen, state=state))
    return out


def partition_meters(meter_rows, now):
    """Split meter rows into (active, stale).

    Expired `awaiting` scopes whose reset passed more than STALE_SCOPE_AFTER ago
    move to `stale` when another meter exists for the same harness that is
    non-awaiting or more recently observed.
    """
    active, stale = [], []
    rows = list(meter_rows or ())
    seen_times = [_t(m['observed_at']) if m.get('observed_at') else None for m in rows]
    for i, m in enumerate(rows):
        is_old_expired = False
        if m.get('state') == 'awaiting':
            resets_t = _t(m['resets_at']) if m.get('resets_at') else None
            seen_t = seen_times[i]
            minutes = m.get('minutes')
            if resets_t is not None and now - resets_t > STALE_SCOPE_AFTER:
                is_old_expired = True
            elif (resets_t is None and seen_t is not None
                  and isinstance(minutes, int) and not isinstance(minutes, bool)
                  and seen_t + timedelta(minutes=minutes) + STALE_SCOPE_AFTER <= now):
                is_old_expired = True
        if is_old_expired:
            has_newer = any(
                j != i and other['harness'] == m['harness'] and (
                    other.get('state') in ('current', 'last_known')
                    or (seen_times[j] is not None and seen_times[i] is not None and seen_times[j] > seen_times[i])
                    or (seen_times[j] is not None and seen_times[i] is None)
                )
                for j, other in enumerate(rows)
            )
            if has_newer:
                stale.append(m)
                continue
        active.append(m)
    return active, stale


CLASS_OF = {'fresh_input': 'input', 'cache_write': 'cache_write', 'cache_read': 'cache_read', 'output': 'output'}
PRICE_STATUSES = ('priced', 'free', 'local', 'missing', 'partial')


def _request_status(res, cost):
    """One request's price status: priced (USD list price), free (a $0 list price), local (runs on this machine), partial (some token
    classes have no price), missing (no list price, or one in another currency)."""
    s = res['status']
    if s == 'free':
        return 'free' if cost is not None else 'missing'  # a free entry priced in another currency has no USD cost: not "free"
    if s == 'local':
        return 'local'
    if s == 'partial':
        return 'partial'
    return 'priced' if s in ('priced', 'assumed') and cost is not None else 'missing'


def _group_status(counts):
    """Status of a group of requests from {status: n}: one status when all agree; free requests beside priced ones still count as priced; any
    mix that holds priced or partial requests is `partial`; a mix with none of those is `missing` when any request lacks a price, and
    otherwise (free beside local) `local`, the one that needs a caveat."""
    kinds = {k for k, n in counts.items() if n}
    if len(kinds) == 1:
        return next(iter(kinds))
    if not kinds:
        return 'missing'
    if kinds == {'priced', 'free'}:
        return 'priced'
    if kinds & {'priced', 'partial'}:
        return 'partial'
    return 'missing' if 'missing' in kinds else 'local'


def _add_class_cost(acc, res, record=None):
    """Add a request's per-class list prices (USD) to `acc`; a class without a price, or an incomplete request, makes `acc` a lower bound."""
    if record is not None and record.get('complete') is False:
        acc['complete'] = False
    if res['currency'] not in ('USD', None) or res['status'] in ('local', 'unpriced'):
        acc['complete'] = False
        return
    is_partial = res['status'] == 'partial'
    for k, v in res['parts'].items():
        if v is None:
            acc['complete'] = False
        else:
            acc[k] += v
            if is_partial:
                acc['partial_known'] += v


def _cost_by_class(acc):
    """{'usd': {class: USD}, 'shares': {class: 0-1 or None}, 'complete': bool, 'partial_known_usd': float}: the list price split by token class. Shares are of the priced part
    only (plus known parts of partial requests), so when `complete` is false they are shares of the known part, never of the whole.
    Invariant for USD groups: sum(usd.values()) == (cost or 0.0) + partial_known_usd."""
    usd = {k: acc[k] for k in ('input', 'cache_write', 'cache_read', 'output')}
    total = sum(usd.values())
    return dict(usd=usd, shares={k: (v / total if total else None) for k, v in usd.items()}, complete=acc['complete'],
                partial_known_usd=acc.get('partial_known', 0.0))


def _new_class_acc():
    return dict.fromkeys(('input', 'cache_write', 'cache_read', 'output'), 0.0) | {'complete': True, 'partial_known': 0.0}


def _finish(g, total, cost_total):
    """Shares, and honest completeness: cost is null when nothing in the group is priced; tokens and cost are lower bounds when a request is
    incomplete (for example a Claude output that was not final) and cost also when one is unpriced."""
    g['tokens_complete'] = g['incomplete_requests'] == 0
    g['cost_complete'] = g['unpriced_requests'] == 0 and g['incomplete_requests'] == 0
    if g['priced_requests'] == 0:
        g['cost'] = None
    if 'price_status_counts' in g:
        g['price_status'] = _group_status(g['price_status_counts'])
    if '_class_acc' in g:
        g['cost_by_class'] = _cost_by_class(g.pop('_class_acc'))
    g['token_share'] = _share(g['total_tokens'], total)
    g['cost_share'] = None if g['cost'] is None else _share(g['cost'], cost_total)


def _thread_share_val(entry, *keys):
    if not isinstance(entry, dict):
        return None
    for k in keys:
        v = entry.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def threads(records, assigned, cost_of, limit=10, thread_shares=None):
    """Root threads by tokens. `assigned` is parallel to `records` (prompts.assign_prompts): a request is counted on its root session, a
    subagent's on its parent's. Requests no turn owns go to one `unassigned` row, so the shares always add up to the whole."""
    groups, total = {}, 0
    cost_total = 0.0
    for r, a in zip(records, assigned):
        if r.get('id_synthetic'):
            continue  # an ambiguous identity may overlap an identified request: in no total, as in the cost facts
        key = (a[0], a[1]) if a else None
        g = groups.setdefault(key, dict(
            harness=a[0] if a else None, session=a[1] if a else None, unassigned=a is None, requests=0, total_tokens=0,
            cost=0.0, priced_requests=0, unpriced_requests=0, incomplete_requests=0, first_ts=r['ts'], last_ts=r['ts'],
            models=set(), _model_tokens={}, _efforts=set(), _tiers=set(), _surfaces=set(), project=None,
        ))
        n = sum((r.get('tokens') or {}).get(k) or 0 for k in KINDS)
        g['requests'] += 1
        g['total_tokens'] += n
        total += n
        c = cost_of(r)
        if c is None:
            g['unpriced_requests'] += 1
        else:
            g['cost'] += c
            g['priced_requests'] += 1
            cost_total += c
        g['incomplete_requests'] += r.get('complete') is False
        g['first_ts'], g['last_ts'] = min(g['first_ts'], r['ts']), max(g['last_ts'], r['ts'])
        model_name = r.get('model') or 'unknown'
        g['models'].add(model_name)
        g['_model_tokens'][model_name] = g['_model_tokens'].get(model_name, 0) + n
        effort = r.get('effort')
        if isinstance(effort, str) and effort and effort != 'unknown':
            g['_efforts'].add(effort)
        tariff = r.get('tariff')
        if isinstance(tariff, dict):
            for tk in ('service_tier', 'speed'):
                tv = tariff.get(tk)
                if isinstance(tv, str) and tv and tv != 'unknown':
                    g['_tiers'].add(tv)
        surf = usage_profiles.client_key(r.get('harness'), r.get('origin'))
        if surf and surf != 'unknown':
            g['_surfaces'].add(surf)
        if g['project'] is None and r.get('thread_kind') != 'subagent':
            g['project'] = r.get('project_label') or r.get('project_id')
    rows = sorted(groups.values(), key=lambda g: (-g['total_tokens'], g['unassigned'], str(g['session'])))
    shares_map = thread_shares or {}
    for g in rows:
        g['models'] = sorted(g['models'])
        mt = g.pop('_model_tokens')
        g['model_mix'] = [
            dict(model=m, tokens=tok, share=_share(tok, g['total_tokens']))
            for m, tok in sorted(mt.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        g['efforts'] = sorted(g.pop('_efforts'))
        g['service_tiers'] = sorted(g.pop('_tiers'))
        g['surfaces'] = sorted(g.pop('_surfaces'))
        sh = None if g['unassigned'] else shares_map.get((g['harness'], g['session']))
        g['quota_share_5h'] = _thread_share_val(sh, 300, '5h')
        g['quota_share_7d'] = _thread_share_val(sh, 10080, '7d')
        _finish(g, total, cost_total)
    shown = rows[:limit]
    rest = rows[limit:]
    return dict(rows=shown, hidden=len(rest), hidden_tokens=sum(g['total_tokens'] for g in rest), total_threads=sum(not g['unassigned'] for g in rows))


def enrich_threads(view, records, assigned, local=frozenset(), max_turns=15, universe=None, memo=None):
    """Opt-in (`usage --titles`): a human title and what a thread seems to have made, read from the local logs of its `max_turns` largest turns
    through turn_context (no network, nothing stored, only logs the history recorded as collected on this machine: `local`, as for
    `top --keep-text`). A turn's size counts its rolled-up subagent requests; only parent requests supply a log path. Everything is a sample
    and says so: PR numbers are references seen (a final message or merge command may only mention one), `pr_create_commands` counts `gh pr create`
    runs whether or not they succeeded, and commit subjects are the (at most five) subjects git showed during the turn. Outcomes cover each sampled turn whole, even where a window cuts it.
    `universe` = (records, assigned) of the whole history: a turn's parent log paths come from there, since the parent request may lie outside `records`' range.
    `memo` is shared between calls so a turn both tables sample is read once."""
    from tokenatlas import prompt_store, prompt_text, provenance, turn_context
    by_thread = {}
    for r, a in zip(records, assigned):
        if a and not r.get('id_synthetic'):
            by_thread.setdefault((a[0], a[1]), []).append((r, a))
    memo = {} if memo is None else memo
    if 'sources' not in memo:
        memo['sources'] = {}
        memo['session_sources'] = {}
        for r, a in zip(*(universe or (records, assigned))):
            if a and a[3] == 'own' and not r.get('id_synthetic'):
                locs = [x for x in provenance.local_sources(r.get('sources')) if x in local]
                if locs:
                    memo['session_sources'].setdefault((a[0], a[1]), set()).update(locs)
                    if a[2]:
                        memo['sources'].setdefault((a[0], a[1], a[2]), set()).update(locs)
    with turn_context.reading_once():
        for row in (view or {}).get('rows', ()):
            if row['unassigned']:
                continue
            turns = {}
            for r, a in by_thread.get((row['harness'], row['session']), ()):
                if not a[2]:
                    continue
                t = turns.setdefault(a[2], dict(tokens=0, first=r['ts'], last=r['ts']))
                t['tokens'] += sum((r.get('tokens') or {}).get(k) or 0 for k in KINDS)
                t['first'], t['last'] = min(t['first'], r['ts']), max(t['last'], r['ts'])
            chosen = sorted(turns.items(), key=lambda kv: (-kv[1]['tokens'], kv[0]))[:max_turns]
            title, title_source, first_input = None, None, None
            refs, creates, subjects, edits, subagents, readable, edits_seen = set(), 0, set(), 0, 0, 0, 0
            added = removed = 0
            lines_seen = lines_missing = False
            for turn_id, t in sorted(chosen, key=lambda kv: kv[1]['first']):
                key = (row['harness'], row['session'], turn_id)
                sources = memo['sources'].get(key)
                if not sources:
                    continue
                if key not in memo:
                    memo[key] = turn_context.turn_context(row['harness'], sorted(sources), row['session'], turn_id, t['first'], t['last'])
                ctx = memo[key]
                if prompt_store._blank(ctx):
                    continue  # deleted log, textless digest or unknown format: unreadable, not "did nothing"
                readable += 1
                if not title and ctx.get('title'):
                    title = ctx.get('title')
                    title_source = ctx.get('title_source')
                if not first_input:
                    inp_first = (ctx.get('inputs') or {}).get('first')
                    if isinstance(inp_first, str) and inp_first.strip():
                        first_input = inp_first
                prs = ctx['outcomes']['prs']
                refs.update(x.lstrip('#') for x in prs if x != 'created')
                creates += 'created' in prs  # turns where `gh pr create` ran; a turn counts once
                subjects.update(ctx['outcomes']['commits'])
                act = ctx['activity']
                if isinstance(act.get('edits'), int):
                    edits += act['edits']
                    edits_seen += 1
                lines_missing |= bool(act.get('edits')) and not isinstance(act.get('lines_added'), int)  # edits whose size is unknown
                if isinstance(act.get('lines_added'), int) and isinstance(act.get('lines_removed'), int):
                    added += act['lines_added']
                    removed += act['lines_removed']
                    lines_seen = True
                if isinstance(act.get('subagents'), int):
                    subagents += act['subagents']
            if not title:
                sess_sources = memo.get('session_sources', {}).get((row['harness'], row['session']))
                if sess_sources:
                    tkey = ('__session_title__', row['harness'], row['session'], tuple(sorted(sess_sources)))
                    if tkey not in memo:
                        memo[tkey] = turn_context.session_title(row['harness'], sorted(sess_sources), row['session'])
                    title, title_source = memo[tkey]
                if not title and first_input:
                    title = prompt_text.sanitize(first_input, 200)
                    title_source = 'first_prompt' if title else None
            row['title'] = title
            row['title_source'] = title_source
            row['context_turns'] = dict(read=readable, sampled=len(chosen), of=len(turns))
            row['made'] = None if not readable else dict(
                pr_refs=sorted(refs, key=lambda x: (len(x), x)), pr_create_commands=creates, commit_subjects=len(subjects),
                edits=edits if edits_seen else None, edits_partial=bool(edits_seen) and edits_seen < readable, subagents=subagents,
                lines_added=added if lines_seen else None, lines_removed=removed if lines_seen else None, lines_partial=lines_missing)
    return view


def _ag_bucket_of_record(r):
    provider = r.get('provider')
    if provider == 'google':
        return 'gemini'
    if provider in ('anthropic', 'openai'):
        return 'third_party'
    return None


def _ag_reset_info(item, now):
    """Extract (window_label, bucket_name, resets_at_iso) from an Antigravity 429 rejection row, or None."""
    if not isinstance(item, dict) or item.get('harness') != 'antigravity':
        return None
    quota = item.get('quota')
    if not isinstance(quota, dict) or quota.get('status') != 'rejected':
        return None
    observed = quota_status._time(item.get('ts'))
    if observed is None or observed > now:
        return None
    limit_id = quota.get('limit_id')
    if isinstance(limit_id, str) and limit_id in ('gemini', 'third_party'):
        bucket = limit_id
    else:
        bucket = _ag_bucket_of_record(item)
    if bucket is None:
        return None
    windows = quota.get('windows')
    if isinstance(windows, (list, tuple)):
        for w in windows:
            if isinstance(w, dict) and w.get('minutes') in (300, 10080):
                resets_iso = quota_status._utc_iso(w.get('resets_at'))
                if resets_iso:
                    return (WINDOW_LABEL[w['minutes']], bucket, resets_iso)
    resets_iso = quota_status._utc_iso(quota.get('resets_at'))
    if not resets_iso:
        return None
    resets_dt = quota_status._time(resets_iso)
    reached = str(quota.get('reached') or '').lower()
    if reached in ('weekly', 'seven_day') or (resets_dt is not None and (resets_dt - observed).total_seconds() > 6 * 3600):
        win = '7d'
    else:
        win = '5h'
    return (win, bucket, resets_iso)


def antigravity_buckets(records, table, now=None, quota_events=(), memo=None):
    """Split Antigravity observed 5h and 7d activity (relative to `now`) into `gemini` vs `third_party`."""
    now = now or datetime.now(timezone.utc)
    ag_records = [r for r in (records or ()) if isinstance(r, dict) and not r.get('id_synthetic') and r.get('harness') == 'antigravity']
    resets = {}  # (win, bucket) -> (resets_dt, resets_iso)
    for src in (records or ()), (quota_events or ()):
        for item in src:
            info = _ag_reset_info(item, now)
            if info is None:
                continue
            win, bucket, resets_iso = info
            rdt = quota_status._time(resets_iso)
            if rdt is None:
                continue
            prev = resets.get((win, bucket))
            if prev is None or rdt > prev[0]:
                resets[(win, bucket)] = (rdt, resets_iso)
    if not ag_records and not resets:
        return None
    cost_of = insights.memo_cost(table, memo if memo is not None else {})
    spans = {'5h': timedelta(hours=5), '7d': timedelta(days=7)}
    out = {'now': now.isoformat()}
    for win, span in spans.items():
        buckets = {}
        for name in ('gemini', 'third_party'):
            rinfo = resets.get((win, name))
            anchored = False
            if rinfo is not None and now - span < rinfo[0] <= now:
                lo = rinfo[0]
                anchored = True
            else:
                lo = now - span
            reqs = toks = priced = unpriced = incomplete = 0
            cost_sum = 0.0
            for r in ag_records:
                if _ag_bucket_of_record(r) != name:
                    continue
                ts = quota_status._time(r.get('ts'))
                if ts is None or ts < lo or ts > now:
                    continue
                reqs += 1
                toks += sum((r.get('tokens') or {}).get(k) or 0 for k in KINDS)
                incomplete += r.get('complete') is False
                c = cost_of(r)
                if c is None:
                    unpriced += 1
                else:
                    cost_sum += c
                    priced += 1
            buckets[name] = dict(
                requests=reqs,
                total_tokens=toks,
                tokens_complete=incomplete == 0,
                cost=cost_sum if priced > 0 else (0.0 if reqs == 0 else None),
                cost_complete=unpriced == 0 and incomplete == 0,
                latest_reset_at=rinfo[1] if rinfo else None,
                window_start=lo.isoformat(),
                anchored_to_reset=anchored,
            )
        out[win] = buckets
    return out


def _by_project(records, assigned, cost_of, total, cost_total, limit=20):
    """Top projects by observed tokens, each with its top 5 root threads and per-project share."""
    projects = {}
    paired = zip(records, assigned) if assigned is not None else ((r, None) for r in records)
    for r, a in paired:
        if r.get('id_synthetic'):
            continue
        pid = r.get('project_id') or r.get('project_label') or 'unknown'
        label = r.get('project_label') or r.get('project_id') or 'unknown'
        p = projects.setdefault(pid, dict(
            project_id=pid, project=label, requests=0, total_tokens=0,
            cost=0.0, priced_requests=0, unpriced_requests=0, incomplete_requests=0, _threads={},
        ))
        n = sum((r.get('tokens') or {}).get(k) or 0 for k in KINDS)
        c = cost_of(r)
        is_inc = r.get('complete') is False
        p['requests'] += 1
        p['total_tokens'] += n
        p['incomplete_requests'] += is_inc
        if c is None:
            p['unpriced_requests'] += 1
        else:
            p['cost'] += c
            p['priced_requests'] += 1
        t_key = (a[0], a[1]) if a is not None else (r['harness'], r.get('parent_session') or r.get('session') or 'unknown')
        thr = p['_threads'].setdefault(t_key, dict(
            harness=t_key[0], session=t_key[1], requests=0, total_tokens=0,
            cost=0.0, priced=0, unpriced=0, incomplete=0,
        ))
        thr['requests'] += 1
        thr['total_tokens'] += n
        thr['incomplete'] += is_inc
        if c is None:
            thr['unpriced'] += 1
        else:
            thr['cost'] += c
            thr['priced'] += 1
    rows = sorted(projects.values(), key=lambda g: (-g['total_tokens'], str(g['project'])))[:limit]
    out = []
    for p in rows:
        tmap = p.pop('_threads')
        _finish(p, total, cost_total)
        top_t = []
        for thr in sorted(tmap.values(), key=lambda g: (-g['total_tokens'], str(g['session'])))[:5]:
            top_t.append(dict(
                harness=thr['harness'],
                session=thr['session'],
                requests=thr['requests'],
                total_tokens=thr['total_tokens'],
                project_share=_share(thr['total_tokens'], p['total_tokens']),
                cost=thr['cost'] if thr['priced'] > 0 else None,
                cost_complete=thr['unpriced'] == 0 and thr['incomplete'] == 0,
            ))
        p['threads'] = top_t
        out.append(p)
    return out


def build(records, table, quota_rows=(), start=None, end=None, now=None, memo=None, assigned=None, top_threads=10,
          quota_events=(), thread_shares=None, harness=None):
    """The usage view of `records` (already filtered to the range) with `quota_rows` as meters. `assigned` (parallel to `records`) adds the threads table."""
    now = now or datetime.now(timezone.utc)
    shared_memo = memo if memo is not None else {}
    cost_of = insights.memo_cost(table, shared_memo)
    kinds = dict.fromkeys(KINDS, 0)
    groups = {}
    by_provider = {}
    cost, priced, unpriced, incomplete, synthetic = 0.0, 0, 0, 0, 0
    total_class_acc = _new_class_acc()
    latest_claude_ts = None
    for r in records:
        if r.get('id_synthetic'):
            synthetic += 1  # counted, but in no total or share: it may overlap an identified request
            continue
        if r.get('harness') == 'claude':
            cts = quota_status._time(r.get('ts'))
            if cts is not None and cts <= now and (latest_claude_ts is None or cts > latest_claude_ts):
                latest_claude_ts = cts
        tokens = r.get('tokens') or {}
        group = groups.setdefault((r['harness'], r.get('provider'), r.get('model') or 'unknown'),
                                  dict(harness=r['harness'], provider=r.get('provider'), model=r.get('model') or 'unknown', requests=0,
                                       tokens=dict.fromkeys(KINDS, 0), cost=0.0, priced_requests=0, unpriced_requests=0, incomplete_requests=0,
                                       price_status_counts=dict.fromkeys(PRICE_STATUSES, 0), _class_acc=_new_class_acc()))
        group['requests'] += 1
        raw_prov = r.get('provider') or 'unknown'
        canon_prov = pricing.canonical_provider(r.get('provider'), table)
        prov = by_provider.setdefault(canon_prov, dict(
            provider=canon_prov, is_local=pricing.is_local_provider(canon_prov, table), _raw_providers=set(),
            requests=0, tokens=dict.fromkeys(KINDS, 0), cost=0.0, priced_requests=0, unpriced_requests=0,
            incomplete_requests=0, price_status_counts=dict.fromkeys(PRICE_STATUSES, 0), _class_acc=_new_class_acc()))
        prov['_raw_providers'].add(raw_prov)
        prov['requests'] += 1
        for kind in KINDS:
            n = tokens.get(kind) or 0
            kinds[kind] += n
            group['tokens'][kind] += n
            prov['tokens'][kind] += n
        c = cost_of(r)
        res = insights.memo_row(r, table, shared_memo)[1]
        req_status = _request_status(res, c)
        group['price_status_counts'][req_status] += 1
        prov['price_status_counts'][req_status] += 1
        _add_class_cost(group['_class_acc'], res, r)
        _add_class_cost(prov['_class_acc'], res, r)
        _add_class_cost(total_class_acc, res, r)
        if c is None:
            group['unpriced_requests'] += 1
            prov['unpriced_requests'] += 1
            unpriced += 1
        else:
            group['cost'] += c
            group['priced_requests'] += 1
            prov['cost'] += c
            prov['priced_requests'] += 1
            cost += c
            priced += 1
        if r.get('complete') is False:
            group['incomplete_requests'] += 1
            prov['incomplete_requests'] += 1
            incomplete += 1
    total = sum(kinds.values())
    rows = []
    for g in groups.values():
        g['total_tokens'] = sum(g['tokens'].values())
        _finish(g, total, cost)
        rows.append(g)
    rows.sort(key=lambda g: (-g['total_tokens'], g['harness'], g['model']))
    providers = []
    for p in by_provider.values():
        p['raw_providers'] = sorted(p.pop('_raw_providers'))
        p['total_tokens'] = sum(p['tokens'].values())
        _finish(p, total, cost)
        p['cost_usd'] = p['cost']
        providers.append(p)
    providers.sort(key=lambda p: (-p['total_tokens'], p['provider']))
    by_harness = {}
    for g in rows:
        h = by_harness.setdefault(g['harness'], dict(harness=g['harness'], requests=0, total_tokens=0, cost=0.0, priced_requests=0, unpriced_requests=0, incomplete_requests=0,
                                                         price_status_counts=dict.fromkeys(PRICE_STATUSES, 0)))
        for k in ('requests', 'total_tokens', 'priced_requests', 'unpriced_requests', 'incomplete_requests'):
            h[k] += g[k]
        for k, n in g['price_status_counts'].items():
            h['price_status_counts'][k] += n
        h['cost'] += g['cost'] or 0.0
    for h in by_harness.values():
        _finish(h, total, cost)
    total_status_counts = dict.fromkeys(PRICE_STATUSES, 0)
    for g in rows:
        for k, n in g['price_status_counts'].items():
            total_status_counts[k] += n
    all_meter_rows = meters(quota_rows, now)
    meter_rows, stale_meter_rows = partition_meters(all_meter_rows, now)
    has_active_claude_meter = any(m['harness'] == 'claude' and m['state'] == 'current' for m in meter_rows)
    claude_silent = (
        latest_claude_ts is not None
        and (now - latest_claude_ts) <= timedelta(days=2)
        and not has_active_claude_meter
    )
    thread_view = threads(records, assigned, cost_of, top_threads, thread_shares=thread_shares) if assigned is not None else None
    ag_buckets = antigravity_buckets(records, table, now=now, quota_events=quota_events, memo=shared_memo)
    project_rows = _by_project(records, assigned, cost_of, total, cost)
    metered = {m['harness'] for m in meter_rows}
    scope = {h['harness'] for h in by_harness.values()} | ({harness} if harness else set())
    meter_notes = [dict(harness=h, note=harnesses.meter_note(h)) for h in harnesses.NAMES if h in scope and h not in metered]
    return dict(
        meter_notes=meter_notes,
        threads=thread_view,
        window=dict(start=start.isoformat() if start else None, end=end.isoformat() if end else None, now=now.isoformat()),
        meters=meter_rows,
        stale_meters=stale_meter_rows,
        totals=dict(requests=len(records) - synthetic, total_tokens=total, tokens=kinds, token_shares={k: _share(v, total) for k, v in kinds.items()},
                    cost=cost if priced else None, cost_complete=unpriced == 0 and incomplete == 0, tokens_complete=incomplete == 0, unpriced_requests=unpriced, incomplete_requests=incomplete,
                    synthetic_identity_requests=synthetic, cost_by_class=_cost_by_class(total_class_acc),
                    price_status=_group_status(total_status_counts) if any(total_status_counts.values()) else None),
        harnesses=sorted(by_harness.values(), key=lambda h: (-h['total_tokens'], h['harness'])),
        providers=providers,
        models=rows,
        by_project=project_rows,
        antigravity_buckets=ag_buckets,
        claude_statusline_silent=claude_silent,
        notes=(['Requests with an ambiguous identity (synthetic ids) are left out of every total and share: they may overlap identified requests.'] if synthetic else [])
        + ['Meters are the vendor\'s account-wide counters (every device, chat and cloud use); the shares are shares of what tokenatlas saw in this range.',
               'Costs are list prices, not what was paid; "≥" marks a lower bound because some requests have no price or incomplete counters.'])


def _bucket(ts, by, tz):
    """Local calendar day, or the Monday of the local ISO week, as an ISO date."""
    d = _t(ts).astimezone(tz).date()
    return (d - timedelta(days=d.weekday()) if by == 'week' else d).isoformat()


def _month_start(y, m, tz):
    return datetime(y, m, 1, tzinfo=tz) if tz else datetime(y, m, 1).astimezone()  # tz None: the platform's rules for that date


def _bucket_span(bucket, by, tz):
    d = datetime.fromisoformat(bucket)
    first = datetime(d.year, d.month, d.day, tzinfo=tz) if tz else datetime(d.year, d.month, d.day).astimezone()
    nxt = d + timedelta(days=7 if by == 'week' else 1)
    return first, (datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz) if tz else datetime(nxt.year, nxt.month, nxt.day).astimezone())


def trend(records, table, by='day', tz=None, memo=None, start=None, end=None, now=None):
    """TOKEN-230: token mix and list-price cost per local day or week, per harness and model. Same rules as `build`: synthetic-identity requests
    are in no bucket; tokens and cost are lower bounds when a request is incomplete or unpriced (never a 0). `cache_read_share` is the cache-read
    share of the bucket's tokens, so a rising or falling cache share shows up. Buckets are sorted oldest first; days without requests are absent."""
    if by not in ('day', 'week'):
        raise ValueError("by must be 'day' or 'week'")
    now = now or datetime.now(timezone.utc)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})
    cells, synthetic = {}, 0
    for r in records:
        if r.get('id_synthetic'):
            synthetic += 1
            continue
        key = (_bucket(r['ts'], by, tz), r['harness'], r.get('provider'), r.get('model') or 'unknown')
        g = cells.setdefault(key, dict(bucket=key[0], harness=key[1], provider=key[2], model=key[3], requests=0, tokens=dict.fromkeys(KINDS, 0), cost=0.0,
                                       priced_requests=0, unpriced_requests=0, incomplete_requests=0))
        g['requests'] += 1
        for k in KINDS:
            g['tokens'][k] += (r.get('tokens') or {}).get(k) or 0
        c = cost_of(r)
        if c is None:
            g['unpriced_requests'] += 1
        else:
            g['cost'] += c
            g['priced_requests'] += 1
        g['incomplete_requests'] += r.get('complete') is False

    def finish(g):
        g['total_tokens'] = sum(g['tokens'].values())
        g['cache_read_share'] = _share(g['tokens']['cache_read'], g['total_tokens'])
        g['tokens_complete'] = g['incomplete_requests'] == 0
        g['cost_complete'] = g['unpriced_requests'] == 0 and g['incomplete_requests'] == 0
        if g['priced_requests'] == 0:
            g['cost'] = None
        return g

    def merge(parts, **ident):
        g = dict(ident, requests=0, tokens=dict.fromkeys(KINDS, 0), cost=0.0, priced_requests=0, unpriced_requests=0, incomplete_requests=0)
        for p in parts:
            for f in ('requests', 'priced_requests', 'unpriced_requests', 'incomplete_requests'):
                g[f] += p[f]
            g['cost'] += p['cost'] or 0.0
            for k in KINDS:
                g['tokens'][k] += p['tokens'][k]
        return finish(g)

    rows = []
    for bucket in sorted({k[0] for k in cells}):
        mine = [g for k, g in cells.items() if k[0] == bucket]
        harnesses = []
        for h in sorted({g['harness'] for g in mine}):
            hm = [g for g in mine if g['harness'] == h]
            row = merge(hm, bucket=bucket, harness=h)
            row['models'] = sorted((finish(dict(g)) for g in hm), key=lambda g: (-sum(g['tokens'].values()), g['model']))
            harnesses.append(row)
        harnesses.sort(key=lambda g: (-g['total_tokens'], g['harness']))
        total = merge(mine, bucket=bucket)
        lo, hi = _bucket_span(bucket, by, tz)
        upper = min(x for x in (end, now) if x is not None)
        total['partial'] = (start is not None and start > lo) or hi > upper  # the range or today cuts the bucket: a short bar is not a drop
        total['harnesses'] = harnesses
        rows.append(total)
    return dict(by=by, timezone=str(tz) if tz else 'local', buckets=rows, synthetic_identity_requests=synthetic)


def render_trend(view, mix=24):
    """Text for `trend`: one block per bucket (all harnesses), then a line per harness with its token-mix bar and list price."""
    out = ['', f"Token mix and list price per {view['by']} ({view.get('timezone', 'local')}; ▏ input  ▒ cache write  ▓ cache read  █ output; cache read share in %)"]
    if not view['buckets']:
        return out + ['  no requests in this range']

    def mixbar(g):
        if not g['total_tokens']:
            return ' ' * mix
        out, done, acc = '', 0, 0.0
        for k, sym in zip(KINDS, '▏▒▓█'):
            acc += g['tokens'][k] / g['total_tokens'] * mix
            out += sym * (round(acc) - done)  # cumulative rounding: never wider than `mix`
            done = round(acc)
        return out.ljust(mix)

    for b in view['buckets']:
        label = b['bucket'] + (' (week of)' if view['by'] == 'week' else '') + (' partial' if b.get('partial') else '')
        out.append(f"  {label:<22} {_tok(b):>8} {_money(b['cost'], b['cost_complete']):>12}")
        for h in b['harnesses']:
            out.append(f"    {h['harness']:<18} {_tok(h):>8} {_money(h['cost'], h['cost_complete']):>12}  {mixbar(h)} cache read {_pct(h['cache_read_share'])}")
    return out


def messages_trend(records, assigned, table, by='day', tz=None, memo=None, start=None, end=None, now=None):
    """TOKEN-243: distinct user turns (`turns`) and API calls (`requests`) per day or week, broken down by model, surface (+ subagents) and harness."""
    if by not in ('day', 'week'):
        raise ValueError("by must be 'day' or 'week'")
    now = now or datetime.now(timezone.utc)
    records_list = list(records or ())
    if assigned is None:
        from tokenatlas import prompts
        assigned_list = prompts.assign_prompts(records_list) if records_list else []
    else:
        assigned_list = list(assigned)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})

    def new_acc():
        return dict(turns=set(), requests=0, total_tokens=0, cost=0.0, priced=0, unpriced=0, incomplete=0)

    def add_acc(acc, turn_key, n, c, is_inc):
        if turn_key is not None:
            acc['turns'].add(turn_key)
        acc['requests'] += 1
        acc['total_tokens'] += n
        acc['incomplete'] += is_inc
        if c is None:
            acc['unpriced'] += 1
        else:
            acc['cost'] += c
            acc['priced'] += 1

    def finish_acc(acc, **extra):
        t_count = len(acc['turns'])
        cost_val = acc['cost'] if acc['priced'] > 0 else None
        out_row = dict(
            extra,
            turns=t_count,
            requests=acc['requests'],
            total_tokens=acc['total_tokens'],
            tokens_complete=acc['incomplete'] == 0,
            cost=cost_val,
            cost_complete=acc['unpriced'] == 0 and acc['incomplete'] == 0,
            tokens_per_turn=(acc['total_tokens'] / t_count) if t_count else None,
            cost_per_turn=(cost_val / t_count) if (t_count and cost_val is not None) else None,
        )
        return out_row

    buckets_data = {}
    tot_all = new_acc()
    tot_models = {}
    tot_surfaces = {}
    tot_harnesses = {}
    synthetic = 0

    for r, a in zip(records_list, assigned_list):
        if r.get('id_synthetic'):
            synthetic += 1
            continue
        bkey = _bucket(r['ts'], by, tz)
        if a is not None and a[2] is not None:
            turn_key = (a[0], a[1], a[2])
        elif r.get('turn_id') is not None:
            turn_key = (r['harness'], r.get('session'), r.get('turn_id'))
        else:
            turn_key = None
        n = sum((r.get('tokens') or {}).get(k) or 0 for k in KINDS)
        c = cost_of(r)
        is_inc = r.get('complete') is False
        harness = r['harness']
        provider = r.get('provider')
        model = r.get('model') or 'unknown'
        surface = 'subagents' if r.get('thread_kind') == 'subagent' else usage_profiles.client_key(harness, r.get('origin'))

        slot = buckets_data.setdefault(bkey, dict(total=new_acc(), models={}, surfaces={}, harnesses={}))
        add_acc(slot['total'], turn_key, n, c, is_inc)
        add_acc(slot['models'].setdefault((harness, provider, model), new_acc()), turn_key, n, c, is_inc)
        add_acc(slot['surfaces'].setdefault(surface, new_acc()), turn_key, n, c, is_inc)
        add_acc(slot['harnesses'].setdefault(harness, new_acc()), turn_key, n, c, is_inc)

        add_acc(tot_all, turn_key, n, c, is_inc)
        add_acc(tot_models.setdefault((harness, provider, model), new_acc()), turn_key, n, c, is_inc)
        add_acc(tot_surfaces.setdefault(surface, new_acc()), turn_key, n, c, is_inc)
        add_acc(tot_harnesses.setdefault(harness, new_acc()), turn_key, n, c, is_inc)

    def format_models(m_map):
        items = [finish_acc(acc, harness=h, provider=p, model=m) for (h, p, m), acc in m_map.items()]
        items.sort(key=lambda g: (-g['turns'], -g['total_tokens'], g['harness'], g['model']))
        return items

    def format_surfaces(s_map):
        items = [finish_acc(acc, surface=s) for s, acc in s_map.items()]
        items.sort(key=lambda g: (-g['turns'], -g['total_tokens'], g['surface']))
        return items

    def format_harnesses(h_map):
        items = [finish_acc(acc, harness=h) for h, acc in h_map.items()]
        items.sort(key=lambda g: (-g['turns'], -g['total_tokens'], g['harness']))
        return items

    rows = []
    for bkey in sorted(buckets_data):
        slot = buckets_data[bkey]
        lo, hi = _bucket_span(bkey, by, tz)
        upper = min(x for x in (end, now) if x is not None)
        partial = (start is not None and start > lo) or hi > upper
        row = finish_acc(slot['total'], bucket=bkey, partial=partial)
        row['by_model'] = format_models(slot['models'])
        row['by_surface'] = format_surfaces(slot['surfaces'])
        row['by_harness'] = format_harnesses(slot['harnesses'])
        rows.append(row)

    totals = finish_acc(tot_all)
    totals['by_model'] = format_models(tot_models)
    totals['by_surface'] = format_surfaces(tot_surfaces)
    totals['by_harness'] = format_harnesses(tot_harnesses)

    return dict(
        by=by,
        timezone=str(tz) if tz else 'local',
        totals=totals,
        buckets=rows,
        synthetic_identity_requests=synthetic,
    )


def render_messages_text(view):
    """Terminal rendering for `messages_trend`: turns, API calls, tokens/turn, cost/turn over time and by model/surface."""
    out = ['', f"Messages / turns per {view['by']} ({view.get('timezone', 'local')})"]
    if not view.get('buckets'):
        return out + ['  no requests in this range']
    t = view['totals']
    tpt = '–' if t['tokens_per_turn'] is None else compact(round(t['tokens_per_turn']))
    cpt = _money(t['cost_per_turn'], t['cost_complete'])
    out.append(f"  Total: {t['turns']:,} turns · {t['requests']:,} requests · {tpt} tok/turn · {cpt}/turn")
    out.append(f"  {'Bucket':<22} {'Turns':>6} {'Req':>7} {'Tokens':>8} {'Tok/turn':>9} {'Cost/turn':>10}")
    for b in view['buckets']:
        label = b['bucket'] + (' (week of)' if view['by'] == 'week' else '') + (' partial' if b.get('partial') else '')
        btpt = '–' if b['tokens_per_turn'] is None else compact(round(b['tokens_per_turn']))
        bcpt = _money(b['cost_per_turn'], b['cost_complete'])
        out.append(f"  {label:<22} {b['turns']:>6,} {b['requests']:>7,} {_tok(b):>8} {btpt:>9} {bcpt:>10}")
    if t.get('by_model'):
        out.append('  By model:')
        for m in t['by_model'][:8]:
            mtpt = '–' if m['tokens_per_turn'] is None else compact(round(m['tokens_per_turn']))
            out.append(f"    {terminal_safe(m['model'])[:30]:<30} {m['turns']:>5,} turns · {m['requests']:>6,} req · {mtpt:>7}/turn · {_money(m['cost'], m['cost_complete']):>10}")
    if t.get('by_surface'):
        out.append('  By surface:')
        for s in t['by_surface'][:8]:
            stpt = '–' if s['tokens_per_turn'] is None else compact(round(s['tokens_per_turn']))
            out.append(f"    {terminal_safe(s['surface'])[:30]:<30} {s['turns']:>5,} turns · {s['requests']:>6,} req · {stpt:>7}/turn · {_money(s['cost'], s['cost_complete']):>10}")
    return out


PLAN_PROVIDER = {'claude': 'anthropic', 'codex': 'openai'}  # a plan covers its vendor's own models, not Bedrock, an API key or a local server


def plan_value(records, table, plan_prices, tz=None, end=None, now=None, memo=None, months=None):
    """TOKEN-231: per harness with an owner-entered monthly plan price (`plan price set`) and per local calendar month: the list-price value of what
    tokenatlas saw versus the plan price. Pass the whole history (`records`): `months` = (first, last) 'YYYY-MM' limits the rows, and the earliest
    request per harness marks the month collection began as `partial`. An API-equivalent estimate, not a bill and not what the vendor counts: use on
    other devices, chat and cloud may be missing, so a value is a floor (`seen_only`); today's price is applied to every month and several accounts
    would be summed. Only the vendor's own provider counts (others are `excluded_requests`). `partial`: today, `end` or the start of collection cuts the
    month, yet the full monthly price is compared. `multiple` = value / price. `break_even_reached` is true when the floor already reaches the price,
    false when it is complete and below it, null when it is a floor below the price (unknown); `to_break_even` is then an upper bound
    (`to_break_even_upper_bound`). No provider account data is read."""
    now = now or datetime.now(timezone.utc)
    cost_of = insights.memo_cost(table, memo if memo is not None else {})
    cells, first_seen, excluded = {}, {}, 0
    for r in records:
        h = r['harness']
        if r.get('id_synthetic') or h not in (plan_prices or {}):
            continue
        if r.get('provider') != PLAN_PROVIDER.get(h):
            excluded += 1
            continue
        d = _t(r['ts']).astimezone(tz)
        first_seen[h] = min(first_seen.get(h, d), d)
        g = cells.setdefault((h, d.year, d.month), dict(value=0.0, priced=0, unpriced=0, incomplete=0, requests=0))
        g['requests'] += 1
        c = cost_of(r)
        if c is None:
            g['unpriced'] += 1
        else:
            g['value'] += c
            g['priced'] += 1
        g['incomplete'] += r.get('complete') is False
    rows = []
    for (harness, y, m), g in sorted(cells.items(), key=lambda kv: (kv[0][0], kv[0][1:])):
        label = f'{y:04d}-{m:02d}'
        if months and not months[0] <= label <= months[1]:
            continue
        price = float(plan_prices[harness])
        first, nxt = _month_start(y, m, tz), _month_start(y + (m == 12), m % 12 + 1, tz)
        upper = min(x for x in (end, now) if x is not None)
        partial = nxt > upper or first_seen[harness] > first
        value = g['value'] if g['priced'] else None
        complete = g['unpriced'] == 0 and g['incomplete'] == 0
        reached = None if value is None else (True if value >= price else (False if complete else None))
        rows.append(dict(harness=harness, month=label, plan_price=price, value=value, requests=g['requests'], partial=partial, value_complete=complete,
                         multiple=None if value is None else value / price, break_even_reached=reached,
                         to_break_even=None if value is None else max(0.0, price - value), to_break_even_upper_bound=not complete))
    return dict(rows=rows, seen_only=True, excluded_requests=excluded)


def _usd(x):
    return f'${x:,.0f}' if x >= 100 else f'${x:,.2f}'


def render_plan_value(view):
    if not view['rows']:
        return []
    out = ['', 'List-price value versus your plan price (an API-equivalent estimate of what tokenatlas saw; not what you paid, not what the vendor counts)']
    for r in view['rows']:
        lb = '' if r['value_complete'] else '≥'
        if r['value'] is None:
            line = f"value n/a (no priced request) vs {_usd(r['plan_price'])}/month"
        else:
            line = f"{lb}{_usd(r['value'])} vs {_usd(r['plan_price'])}/month = {lb}{r['multiple']:.2f}×"
            if r['break_even_reached']:
                line += ' · break-even reached'
            elif r['break_even_reached'] is False:
                line += f" · {_usd(r['to_break_even'])} of list-price use short of break-even"
            else:
                line += f" · at most {_usd(r['to_break_even'])} short of break-even (value is a lower bound)"
        out.append(f"  {r['harness']:<8} {r['month']}{' (partial)' if r['partial'] else '':<10} {line}")
    out.append('  Use on other devices, in chat and in the cloud may be missing, so the value is a floor; a partial month is compared with the full monthly price; today\'s price is applied to every month.')
    if view.get('excluded_requests'):
        out.append(f"  {view['excluded_requests']:,} requests through other providers (API key, Bedrock, local server) are not counted.")
    return out


def render_credits(credits, now, tz, harness=None):
    """Manually entered credits balances, always with the date entered: never a live value, never reduced by usage."""
    out = []
    for h, c in sorted((credits or {}).items()):
        if harness not in (None, h):
            continue
        days = max(0, (now - _t(c['entered_at'])).days)
        bal = f"{c['balance']:,.2f}".removesuffix('.00')
        out.append(f"  {h} credits balance: {bal} as you entered it {_day(c['entered_at'], tz)} ({days} day{'s' if days != 1 else ''} ago; "
                   'a manual note, not a reading: credits are drawn only after the included usage, so tokenatlas cannot update it)')
    return ['', 'Credits'] + out if out else []


def compact(n):
    n = int(n)
    for limit, suffix in ((10**9, 'B'), (10**6, 'M'), (10**3, 'K')):
        if n >= limit:
            v = n / limit
            return f'{v:.1f}{suffix}' if v < 100 else f'{v:.0f}{suffix}'
    return str(n)


def _money(c, complete):
    return 'n/a' if c is None else ('' if complete else '≥') + f'${c:,.2f}'


def _price_note(g):
    """Short text for a model row's price status: free, local, unpriced n/N req, or nothing when fully priced."""
    status, n = g.get('price_status'), g['requests']
    counts = g.get('price_status_counts') or {}
    local_n = counts.get('local', 0)
    missing_n = counts.get('missing', 0) if counts else g['unpriced_requests']
    if status == 'free':
        return 'free ($0 list price)'
    if status == 'local':
        return 'local model, no list price'
    if status == 'missing':
        return f"unpriced {missing_n}/{n} req"
    if status == 'partial':
        if missing_n:
            suffix = f", {local_n} local" if local_n else ''
            return f"unpriced {missing_n}/{n} req{suffix}"
        if local_n:
            return f"{local_n} local req (no list price)"
        return 'some token classes unpriced'
    return ''


def _cost_cell(g):
    """The list-price cell of a model, harness or totals row, worded the same everywhere: $0.00 when free, `local`, `unpriced`, else the
    amount (with "≥" when it is a lower bound)."""
    st = g.get('price_status')
    return {'free': '$0.00', 'local': 'local', 'missing': 'unpriced'}.get(st) or _money(g['cost'], g['cost_complete'])


def _tok(g):
    return ('' if g.get('tokens_complete', True) else '≥') + compact(g['total_tokens'])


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
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    names = [os.environ.get('TZ', '').lstrip(':')]
    try:
        names.append(os.path.realpath('/etc/localtime').partition('zoneinfo/')[2])
    except OSError:
        pass
    for name in names:
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
                continue
    return None  # no IANA zone found: callers convert with the platform's local time for each date (astimezone())


def _day(value, tz):
    return _t(value).astimezone(tz).strftime('%Y-%m-%d')


def render_text(result, tz=None):
    now = _t(result['window']['now'])
    tz = tz or local_zone()  # None converts with the platform's local rules
    out = []
    w = result['window']
    out.append('Usage' + (f" {_day(w['start'], tz)}" if w['start'] else ' all history') + (f" to {_day(w['end'], tz)}" if w['end'] else '')
               + f" ({window_mod.tz_label(tz)}" + (', last 7 days by default' if w.get('default_range') else '') + ')')
    t0 = result['totals']
    if not t0['requests'] and w.get('last_event'):
        out.append(window_mod.empty_message(w['first_event'], w['last_event'], tz))
    out.append('')
    out.append('Plan limits (account-wide; what the vendor counts)')
    if not result['meters'] and not result.get('meter_notes'):
        out.append('  no readings yet (Claude: tokenatlas statusline records them; Codex: written in every rollout)')
    for m in result['meters']:
        who = (m['harness'] + (f" {terminal_safe(m['plan_type'])}" if m['plan_type'] else '') + (f" · {terminal_safe(m['account'])}" if m['account'] else '')
               + (f" · counter {m['inferred_account'] + 1}" if m.get('inferred_account') is not None else ''))
        label = f"{who} {m['window']}"
        if m['used_percent'] is None:
            seen = f" · last seen {m['last_used_percent']:.0f}% on {_day(m['observed_at'], tz)} (stale)" if m.get('last_used_percent') is not None and m.get('observed_at') else ''
            out.append(f'  {label:<24} {"░" * 20}   –   {STATE_NOTE["awaiting" if m["state"] == "awaiting" else "unknown"].strip()}{seen}')
            continue
        reset = f"resets {_local(m['resets_at'], tz)} ({_in(m['resets_at'], now)})" if m['resets_at'] and m['state'] != 'awaiting' else ''
        out.append(f"  {label:<24} {bar(m['used_percent'] / 100)} {m['used_percent']:>3.0f}%  {reset}{STATE_NOTE.get(m['state'], '')}")
    stale_meters = result.get('stale_meters') or ()
    if stale_meters:
        out.append(f"  ({len(stale_meters)} older expired scope{'s' if len(stale_meters) != 1 else ''} hidden; pass --json to inspect stale_meters)")
    for n in result.get('meter_notes') or ():
        out.append(f"  {n['harness']}: {n['note']}")
    if result.get('claude_statusline_silent'):
        out.append('  note: recent Claude requests have no active statusline reading (open Claude Desktop\'s usage tray or run `tokenatlas quota snapshot`).')
    ag = result.get('antigravity_buckets')
    if ag:
        ag_lines = []
        for win in ('5h', '7d'):
            wb = ag.get(win) or {}
            parts = []
            for key, title in (('gemini', 'Gemini'), ('third_party', 'Third-Party')):
                b = wb.get(key) or {}
                if not b.get('requests') and not b.get('latest_reset_at'):
                    continue
                seg = f"{title}: {_tok(b)} ({b['requests']:,} req, {_money(b.get('cost'), b.get('cost_complete'))})"
                if b.get('latest_reset_at'):
                    rdt = _t(b['latest_reset_at'])
                    span = timedelta(hours=5) if win == '5h' else timedelta(days=7)
                    if b.get('anchored_to_reset') and rdt <= now:
                        seg += f" [since reset {_local(b['latest_reset_at'], tz)}]"
                    elif rdt >= now - span:
                        seg += f" [reset {_local(b['latest_reset_at'], tz)}]"
                    else:
                        seg += f" [stale reset {_local(b['latest_reset_at'], tz)}]"
                parts.append(seg)
            if parts:
                ag_lines.append(f"  {win:<3} " + ' · '.join(parts))
        if ag_lines:
            out.append('')
            out.append('Antigravity activity (Gemini vs Third-Party, observed locally)')
            out.extend(ag_lines)
    t = result['totals']
    out.append('')
    out.append(f"Tokens seen by tokenatlas: {('' if t['tokens_complete'] else '≥') + compact(t['total_tokens'])} in {t['requests']:,} requests · list price {_cost_cell(t)}" + (f" ({_price_note(t)})" if _price_note(t) else ''))
    if t['total_tokens']:
        out.append('  ' + '  '.join(f"{s} {KIND_LABEL[k]} {compact(t['tokens'][k])} ({_pct(t['token_shares'][k])})" for k, s in zip(KINDS, '▏▒▓█')))
        out.append('  ' + ''.join(s * max(0, round((t['token_shares'][k] or 0) * 40)) for k, s in zip(KINDS, '▏▒▓█')))
    cbc = t.get('cost_by_class') or {}
    if t['total_tokens'] and any(v is not None for v in (cbc.get('shares') or {}).values()):
        lb = '' if cbc['complete'] else '≥'
        scope_note = ('' if cbc['complete'] else
                      (', priced part only; incl. known partial parts' if cbc.get('partial_known_usd') else ', priced part only'))
        out.append('  cost mix (share of list price' + scope_note + '): ' + '  '.join(
            f"{s} {KIND_LABEL[k]} {_pct(cbc['shares'][CLASS_OF[k]])}" for k, s in zip(KINDS, '▏▒▓█')) + (f"  of {lb}${sum(cbc['usd'].values()):,.2f}"))
    out.append('')
    out.append(f"{'Harness · model':<40} {'Tokens':>8} {'Share':>6} {'List price':>12} {'Cost share':>10}")
    for h in result['harnesses']:
        hnote = _price_note(h)
        out.append(f"{h['harness']:<40} {_tok(h):>8} {_pct(h['token_share']):>6} {_cost_cell(h):>12} {_pct(h['cost_share']):>10}" + (f"  {hnote}" if hnote else ''))
        mine = [g for g in result['models'] if g['harness'] == h['harness']]
        clash = {m for m in (g['model'] for g in mine) if sum(x['model'] == m for x in mine) > 1}
        for g in mine:
            name = '  ' + terminal_safe(g['model']) + (f" ({terminal_safe(g['provider'])})" if g['model'] in clash and g.get('provider') else '')
            money = _cost_cell(g)
            note = _price_note(g)
            out.append(f"{name[:40]:<40} {_tok(g):>8} {_pct(g['token_share']):>6} {money:>12} {_pct(g['cost_share']):>10}" + (f"  {note}" if note else ''))
    if result.get('providers'):
        out.append('')
        out.append(f"{'Provider':<40} {'Tokens':>8} {'Share':>6} {'List price':>12} {'Cost share':>10}")
        for p in result['providers']:
            raw = [rp for rp in (p.get('raw_providers') or ()) if rp != p['provider']]
            suffix = f" (via {', '.join(terminal_safe(rp) for rp in raw)})" if raw else ''
            label = terminal_safe(p['provider']) + suffix
            pnote = _price_note(p)
            out.append(f"{label[:40]:<40} {_tok(p):>8} {_pct(p['token_share']):>6} {_cost_cell(p):>12} {_pct(p['cost_share']):>10}" + (f"  {pnote}" if pnote else ''))
    out.extend(_threads_text(result.get('threads'), tz))
    for k in result.get('windows_skipped') or ():
        out.append(f"\nNo {k['window']} window view for {k['harness']}: {k['reason']}")
    for scoped in result.get('windows') or ():
        out.extend(_window_text(scoped, now, tz))
    out.append('')
    out.extend(result['notes'])
    return '\n'.join(out)


def _threads_text(view, tz, indent=''):
    if not view or not view['rows']:
        return []
    out = ['', f"{indent}Threads using the most (share of the tokens tokenatlas saw in this range)"]
    labels = []
    for g in view['rows']:
        if g['unassigned']:
            label = 'unassigned (no turn owns these requests)'
        elif g.get('title'):
            title = terminal_safe(g['title'])
            label = f"{title[:38] + '…' if len(title) > 40 else title} · {g['harness']} · {_day(g['first_ts'], tz)}"
        else:
            label = f"{terminal_safe(g['project'] or '?')} · {g['harness']} {g['session']} · {_day(g['first_ts'], tz)}"
        labels.append(label)
    width = max(len(label) for label in labels)  # the longest label sets the column: a full session id never pushes the numbers out of line
    for g, label in zip(view['rows'], labels):
        out.append(f"{indent}  {label:<{width}} {_tok(g):>8} {_pct(g['token_share']):>5}  {_money(g['cost'], g['cost_complete']):>10}")
        meta_bits = []
        mix = g.get('model_mix') or []
        if len(mix) > 1:
            meta_bits.append('models: ' + ', '.join(f"{terminal_safe(x['model'])} {_pct(x['share'])}" for x in mix[:3]))
        if g.get('efforts'):
            meta_bits.append('effort: ' + '/'.join(terminal_safe(e) for e in g['efforts']))
        if g.get('service_tiers'):
            meta_bits.append('tier: ' + '/'.join(terminal_safe(t) for t in g['service_tiers']))
        if g.get('quota_share_5h') is not None or g.get('quota_share_7d') is not None:
            qs = []
            if g.get('quota_share_5h') is not None:
                qs.append(f"5h {g['quota_share_5h']:.0f}%")
            if g.get('quota_share_7d') is not None:
                qs.append(f"7d {g['quota_share_7d']:.0f}%")
            meta_bits.append('quota: ' + ', '.join(qs))
        if meta_bits:
            out.append(f"{indent}      " + ' · '.join(meta_bits))
        out.extend(_made_text(g, indent))
    if view['hidden']:
        out.append(f"{indent}  … {view['hidden']} more, {compact(view['hidden_tokens'])} tokens")
    return out


def _made_text(g, indent):
    ctx = g.get('context_turns')
    if ctx is None:
        return []
    if not g.get('made'):
        return [f"{indent}      made: no readable local log"] if ctx['sampled'] else []
    m = g['made']
    bits = ([f"PR refs {', '.join('#' + n for n in m['pr_refs'])}"] if m['pr_refs'] else []) + (
        [f"gh pr create run in {m['pr_create_commands']} turn{'' if m['pr_create_commands'] == 1 else 's'}"] if m['pr_create_commands'] else []) + (
        [f"{m['commit_subjects']} commit subject{'' if m['commit_subjects'] == 1 else 's'}"] if m['commit_subjects'] else []) + (
        [('≥' if m['edits_partial'] else '') + f"{m['edits']} edits"] if m.get('edits') else []) + (
        [f"edit calls wrote {'≥' if m.get('lines_partial') else ''}+{m['lines_added']:,} / replaced {'≥' if m.get('lines_partial') else ''}−{m['lines_removed']:,} lines"] if m.get('lines_added') is not None else [])
    if not bits:
        return []
    if ctx['read'] >= ctx['of']:
        scope = f"in all {ctx['of']} turn{'' if ctx['of'] == 1 else 's'}"
    elif ctx['read'] < ctx['sampled']:
        scope = f"in {ctx['read']} readable of the {ctx['sampled']} largest turns sampled, of {ctx['of']}"
    else:
        scope = f"in {ctx['read']} of the {ctx['of']} turns (the largest)"
    return [f"{indent}      made {scope}: " + ' · '.join(bits)]


def _window_text(scoped, now, tz):
    m = scoped['meter']
    t = scoped['totals']
    bucket = scoped.get('bucket') or (m.get('account') if m['harness'] == 'antigravity' else None)
    who = f"{m['harness']} {bucket}" if bucket else m['harness']
    if m['harness'] == 'codex':
        tail = ''
    elif m.get('resets_at') and m.get('state') == 'current':
        tail = ', resets ' + _local(m['resets_at'], tz)
    elif m.get('resets_at') and m['harness'] == 'antigravity':
        span = timedelta(hours=5) if m['window'] == '5h' else timedelta(days=7)
        rdt = _t(m['resets_at'])
        if now - span < rdt <= now:
            tail = ', since reset ' + _local(m['resets_at'], tz)
        elif rdt > now:
            tail = ', resets ' + _local(m['resets_at'], tz)
        else:
            tail = f" [stale reset {_local(m['resets_at'], tz)}]"
    else:
        tail = ''
    head = f"{who} {m['window']} window ({_local(scoped['window']['start'], tz)} to now{tail})"
    out = ['', f"Inside the current {head}: {('' if t['tokens_complete'] else '≥') + compact(t['total_tokens'])} tokens, list price {_money(t['cost'], t['cost_complete'])}"]
    out.extend(_threads_text(scoped.get('threads'), tz, '  '))
    return out


def scoped_windows(records, rows, table, window, now, assigned_of, memo=None, top_threads=10, harnesses=(), enrich=None, quota_events=()):
    """One section per harness with a meter for `window`: the requests of that harness inside the window. Claude's windows are anchored at
    their reset (`[resets_at - length, now]`); Codex's are rolling (`[now - length, now]`, as limits._fill). For Antigravity, emit per-bucket
    (`gemini`, `third_party`) window views when those buckets have a reset, meter, or activity. Only a meter in state `current` scopes a
    Claude/Codex window; a harness (in `harnesses` or with a meter) without one, with an old or expired reading, or with several counters, is listed under
    `skipped` with the reason, never guessed."""
    out, skipped = [], []
    by_scope = {}
    for m in meters(rows, now):
        if m['window'] == window:
            by_scope.setdefault(m['harness'], []).append(m)
    minutes = {v: k for k, v in WINDOW_LABEL.items()}[window]
    for harness in sorted(set(by_scope) | {h for h in harnesses if h in ('claude', 'codex', 'antigravity')}):
        ms = by_scope.get(harness, [])
        if harness == 'antigravity':
            ag_b = antigravity_buckets(records, table, now=now, quota_events=quota_events, memo=memo)
            wb = (ag_b or {}).get(window) or {}
            emitted = False
            for bucket in ('gemini', 'third_party'):
                bm = [m for m in ms if m.get('account') == bucket]
                m = max(bm, key=lambda x: _t(x['observed_at']) if x.get('observed_at') else datetime.min.replace(tzinfo=timezone.utc)) if bm else None
                b = wb.get(bucket) or {}
                if not b.get('requests') and not b.get('latest_reset_at') and m is None:
                    continue
                if b.get('anchored_to_reset') and b.get('window_start'):
                    start = _t(b['window_start'])
                elif m and m.get('state') == 'current' and m.get('resets_at'):
                    start = _t(m['resets_at']) - timedelta(minutes=minutes)
                else:
                    start = now - timedelta(minutes=minutes)
                chosen = [r for r in records if not r.get('id_synthetic') and r['harness'] == 'antigravity' and _ag_bucket_of_record(r) == bucket and start <= _t(r['ts']) <= now]
                built = build(chosen, table, [], start, None, now, memo, assigned_of(chosen), top_threads)
                if m is not None:
                    built['meter'] = dict(m, account=bucket)
                else:
                    built['meter'] = dict(
                        harness='antigravity', account=bucket, plan_type=None, minutes=minutes, window=window,
                        used_percent=None, last_used_percent=None, remaining_percent=None,
                        resets_at=b.get('latest_reset_at'), observed_at=None, state='unknown',
                    )
                built['bucket'] = bucket
                if enrich is not None:
                    enrich(built['threads'], chosen)
                out.append(built)
                emitted = True
            if not emitted:
                skipped.append(dict(harness=harness, window=window, reason='no reading or activity for this window'))
            continue
        if not ms:
            skipped.append(dict(harness=harness, window=window, reason='no reading for this window'))
            continue
        if len(ms) > 1:
            skipped.append(dict(harness=harness, window=window, reason='several counters (accounts) for this harness'))
            continue
        m = ms[0]
        if m['state'] != 'current' or not m['resets_at']:
            skipped.append(dict(harness=harness, window=window, reason='no current reading: ' + m['state'].replace('_', ' ')))
            continue
        start = now - timedelta(minutes=minutes) if harness == 'codex' else _t(m['resets_at']) - timedelta(minutes=minutes)
        chosen = [r for r in records if r['harness'] == harness and start <= _t(r['ts']) <= now]
        built = build(chosen, table, [], start, None, now, memo, assigned_of(chosen), top_threads)
        built['meter'] = m
        if enrich is not None:
            enrich(built['threads'], chosen)  # the window's own thread rows and requests (its largest turns need not match the main table's)
        out.append(built)
    return out, skipped
