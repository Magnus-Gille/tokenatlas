"""Limit hits: the turn that hit the 5-hour or weekly limit, and what tokenatlas saw filling that window.

A hit is a fact the logs state (a rejected Claude request, or a Codex observation whose rate_limits name a reached limit). What filled the
window is only what these logs contain: usage on claude.ai, ChatGPT or other machines counts toward the same limit but is not seen. Costs are
list prices in USD; a request without a complete USD price is counted as unpriced, never guessed."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from typing import Any

from tokenatlas import harnesses, plan_metadata, prompts, why

PROVIDER = {'claude': 'anthropic', 'codex': 'openai'}
TOP = 3
RETRY_GAP = timedelta(minutes=10)  # rejections without a reset time belong to one hit only within this gap
# The only limit types a shared report or the cost facts may name; any other string is neutral ("other").
PUBLIC_REACHED = frozenset(('five_hour', 'seven_day', 'rate_limit_reached', 'workspace_owner_credits_depleted', 'workspace_member_credits_depleted',
                            'workspace_owner_usage_limit_reached', 'workspace_member_usage_limit_reached', 'window_full'))


def public_reached(reached: object) -> str | None:
    return reached if reached in PUBLIC_REACHED or reached is None else 'other'


def _iso(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else None
    except ValueError:
        return None


def _reset(value: object) -> str | None:
    """A reset time as canonical UTC ISO text, or None: stored or imported text is never exported as it is."""
    at = _iso(value)
    try:
        return at.astimezone(timezone.utc).isoformat() if at is not None and at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _windows(quota: dict[str, Any]) -> list[dict[str, Any]]:
    """The quota's windows, re-validated at the point of use (stored or imported data may predate the validators): a dict with an integer duration of
    1..527040 minutes and a finite used_percent; anything else is skipped."""
    out = []
    for w in (quota or {}).get('windows') or []:
        if not isinstance(w, dict):
            continue
        minutes, used = w.get('minutes'), w.get('used_percent')
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 < minutes <= why.MAX_WINDOW_MINUTES:
            continue
        if isinstance(used, bool) or not isinstance(used, (int, float)) or used != used or used in (float('inf'), float('-inf')):
            continue
        out.append(dict(w, resets_at=_reset(w.get('resets_at'))))
    return out


def _window(quota: dict[str, Any]) -> dict[str, Any] | None:
    """The window that was hit: the one with the highest used_percent (the first on a tie), or None."""
    windows = _windows(quota)
    return max(windows, key=lambda w: w.get('used_percent') or 0) if windows else None


def _scope(row: dict[str, Any]) -> dict[str, Any]:
    """The hit's origin row metadata, for scoped reports only (never exported): project, session, turn, model, effort, agent and provider; and `origin`,
    the series the hit belongs to (limit id, plan type, root session), which quota_share matches a hit to its window instance by."""
    quota = row.get('quota') or {}
    return dict(scope={k: row.get(k) for k in ('project_id', 'project_label', 'session', 'turn_id', 'model', 'effort', 'agent', 'provider')},
                origin=dict(limit_id=quota.get('limit_id'), plan_type=plan_metadata.plan_of(row), session=row.get('parent_session') or row.get('session')))


def label(minutes: int | None, reached: str | None = None) -> str | None:
    """('five_hour' | 'weekly' | raw text, minutes): a window is named by its length, never by its slot."""
    return 'five_hour' if minutes == 300 else 'weekly' if minutes == 10080 else (reached or None)


def _match_retry_hit(claude: dict[Any, Any], recent: dict[Any, Any], key: tuple[Any, ...], resets: str | None, at: datetime) -> dict[str, Any] | None:
    hit = claude.get(key) if resets is not None else None
    if hit is not None:
        return hit
    known = recent.get(key[:2])
    known_reset = known and _iso(known[0]['resets_at'])
    if (known and at - known[1] <= RETRY_GAP
            and (resets is None or known[0]['resets_at'] is None or known[0]['resets_at'] == resets)
            and not (resets is None and known_reset and at >= known_reset)):
        return known[0]
    return None


def _collect_rejected_hits(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found, claude, recent = [], {}, {}
    for event in events:
        quota = event.get('quota') or {}
        if quota.get('status') != 'rejected':
            continue
        window = _window(quota)
        resets = (window.get('resets_at') if window else None) or _reset(quota.get('resets_at'))
        at = prompts._t(event['ts'])
        key = (event['harness'], quota.get('reached'), resets)
        hit = _match_retry_hit(claude, recent, key, resets, at)
        if hit is not None:
            hit['retries'] += 1
            if hit['resets_at'] is None and resets is not None:
                hit['resets_at'] = resets
                claude[key] = hit
            if hit['window_minutes'] is None and window:
                hit['window_minutes'] = window.get('minutes')
            recent[key[:2]] = (hit, at)
            continue
        hit = dict(harness=event['harness'], at=event['ts'], reached=quota.get('reached'),
                   window_minutes=window and window.get('minutes'), resets_at=resets, retries=1,
                   _row=event, **_scope(event))
        if resets is not None:
            claude[key] = hit
        recent[key[:2]] = (hit, at)
        found.append(hit)
    return found


def _open_window_episode(ser: dict[Any, Any], prov: dict[Any, Any], done: dict[Any, Any], found: list[dict[str, Any]], record: dict[str, Any], scope: tuple[Any, ...], session: str, at: datetime, w: dict[str, Any], key: tuple[Any, ...], m: int, reset: datetime | None, opened: set[Any]) -> None:
    p = prov.get(scope)
    if p and at - p['last'] > timedelta(minutes=m):
        prov.pop(scope)
        p = None
    if p and not opened and p['hit'] is not None:
        hit = p['hit']
        hit['window_minutes'], hit['resets_at'] = m, w['resets_at']
        ep_sessions = p['sessions'] | {session}
        prov.pop(scope)
        if reset is not None:
            done.setdefault(key, []).append(reset)
        ser[key] = dict(hit=hit, sessions=ep_sessions, last=at, reset=reset)
        opened.add(key)
        return
    hit = None
    if not (reset is not None and any(abs(reset - r) <= RETRY_GAP for r in done.get(key, ()))):
        hit = dict(harness=record['harness'], at=record['ts'], reached='window_full', window_minutes=m,
                   resets_at=w['resets_at'], retries=1, rolling=True, _row=record, **_scope(record))
        found.append(hit)
        if reset is not None:
            done.setdefault(key, []).append(reset)
    ser[key] = dict(hit=hit, sessions={session}, last=at, reset=reset)
    opened.add(key)


def _window_episode_expired(ep: dict[str, Any] | None, at: datetime, m: int, reset: datetime | None) -> bool:
    if not ep:
        return False
    if at - ep['last'] > timedelta(minutes=m):
        return True
    return bool(reset and ep['reset'] and at >= ep['reset'] and reset - ep['reset'] > timedelta(minutes=m / 2))


def _update_window_series(ser: dict[Any, Any], prov: dict[Any, Any], done: dict[Any, Any], found: list[dict[str, Any]], record: dict[str, Any], scope: tuple[Any, ...], session: str, at: datetime, windows: list[dict[str, Any]]) -> tuple[list[Any], set[Any]]:
    full, opened = [], set()
    for key, ep in list(ser.items()):
        if ep and key[:3] == scope and key[3] == 'window' and at - ep['last'] > timedelta(minutes=key[4]):
            ser[key] = None
    for w in windows:
        m, key, reset = w['minutes'], scope + ('window', w['minutes']), _iso(w['resets_at'])
        ep = ser.get(key)
        if _window_episode_expired(ep, at, m, reset):
            ep = ser[key] = None
        if w['used_percent'] >= 100:
            full.append(key)
            if ep:
                ep['sessions'].add(session)
                ep['last'], ep['reset'] = at, reset or ep['reset']
            else:
                _open_window_episode(ser, prov, done, found, record, scope, session, at, w, key, m, reset, opened)
        elif ep and session in ep['sessions']:
            ser[key] = None
    return full, opened


def _label_hits(ser: dict[Any, Any], keys: list[Any], reached: str, skip: Any = ()) -> None:
    for key in keys:
        hit = ser[key]['hit']
        if hit is not None and hit['reached'] == 'window_full' and key not in skip:
            hit['reached'] = reached


def _apply_reached_label(ser: dict[Any, Any], prov: dict[Any, Any], found: list[dict[str, Any]], record: dict[str, Any], scope: tuple[Any, ...], session: str, at: datetime, reached: str, full: list[Any], opened: set[Any], p: dict[str, Any] | None) -> None:
    open_windows = [k for k, e in ser.items() if e and k[:3] == scope and k[3] == 'window']
    if full:
        labelled = any(ser[k]['hit'] and ser[k]['hit']['reached'] == reached and k not in opened for k in open_windows)
        _label_hits(ser, full, reached, opened if labelled else ())
    elif open_windows:
        _label_hits(ser, open_windows, reached)
    elif p:
        p['sessions'].add(session)
        p['last'] = at
    else:
        hit = dict(harness=record['harness'], at=record['ts'], reached=reached, window_minutes=None,
                   resets_at=None, retries=1, rolling=True, _row=record, **_scope(record))
        found.append(hit)
        prov[scope] = dict(hit=hit, reached=reached, sessions={session}, last=at)


def _record_credits_hit(ser: dict[Any, Any], found: list[dict[str, Any]], record: dict[str, Any], scope: tuple[Any, ...], session: str, at: datetime, reached: str) -> None:
    key = scope + ('credits', reached)
    ep = ser.get(key)
    if ep:
        ep['sessions'].add(session)
        ep['last'] = at
        return
    hit = dict(harness=record['harness'], at=record['ts'], reached=reached, window_minutes=None,
               resets_at=None, retries=1, rolling=True, _row=record, **_scope(record))
    found.append(hit)
    ser[key] = dict(hit=hit, sessions={session}, last=at, reset=None)


def _clear_stale_credits(ser: dict[Any, Any], scope: Any, reached: Any, session: str) -> None:
    for key, ep in list(ser.items()):
        if ep and key[:3] == scope and key[3] == 'credits' and key[4] != reached and session in ep['sessions']:
            ser[key] = None


def _collect_rolling_hits(series: list[dict[str, Any]], found: list[dict[str, Any]]) -> None:
    ser, prov, done = {}, {}, {}
    for record in series:
        quota = record.get('quota') or {}
        if quota.get('status') == 'rejected' or not quota:
            continue
        reached, session, at = quota.get('reached'), record['session'], prompts._t(record['ts'])
        scope = (record['harness'], quota.get('limit_id'), plan_metadata.plan_of(record))
        windows = _windows(quota)
        full, opened = _update_window_series(ser, prov, done, found, record, scope, session, at, windows)
        _clear_stale_credits(ser, scope, reached, session)
        p = prov.get(scope)
        if p and session in p['sessions'] and (p['reached'] != reached or (windows and not full)):
            prov.pop(scope)
            p = None
        if bool(reached) and 'credits' in reached:
            _record_credits_hit(ser, found, record, scope, session, at, reached)
        elif reached:
            _apply_reached_label(ser, prov, found, record, scope, session, at, reached, full, opened, p)


def _subagent_threads(records: list[dict[str, Any]], assigned_map: dict[int, Any]) -> dict[Any, list[Any]]:
    threads = {}
    for r in records:
        if r['thread_kind'] == 'subagent' and assigned_map[id(r)]:
            threads.setdefault(prompts._thread(r), []).append((prompts._t(r['ts']), tuple(assigned_map[id(r)][:3])))
    for found_turns in threads.values():
        found_turns.sort(key=lambda x: x[0])
    return threads


def _bind_hit_turns_and_windows(found: list[dict[str, Any]], records: list[dict[str, Any]], assignment_records: list[dict[str, Any]], assigned: Any, table: dict[str, Any]) -> None:
    assigned_map = ({id(r): a for r, a in zip(records, prompts.assign_prompts(records))} if assigned is None
                    else {id(r): a for r, a in zip(assignment_records, assigned)})
    threads = _subagent_threads(records, assigned_map)
    pending, window_index = [], _WindowIndex(records, table)
    for hit in found:
        row = hit.pop('_row')
        pending.append((hit, row))
        turn = assigned_map.get(id(row))
        hit['turn'] = tuple(turn[:3]) if turn else (row['harness'], row['session'], row['turn_id']) if row.get('turn_id') else None
        bound = threads.get(prompts._thread(row)) if not turn and row.get('thread_kind') == 'subagent' else None
        if bound:
            at = prompts._t(row['ts'])
            before = [x for x in bound if x[0] <= at]
            hit['turn'] = (before[-1] if before else bound[0])[1]
            hit['_bound'] = True
        hit['window'] = _fill(hit, records, assigned_map, table, window_index)
    loose = [(hit, row) for hit, row in pending if row.get('thread_kind') == 'subagent' and not hit.get('_bound')]
    if loose:
        side = prompts.assign_prompts([*records, *(row for _, row in loose)])[len(records):]
        for (hit, _), turn in zip(loose, side):
            if turn and turn[3] == 'rolled_up':
                hit['turn'] = tuple(turn[:3])
    for hit in found:
        hit.pop('_bound', None)


def limit_hits(records: list[dict[str, Any]], events: list[dict[str, Any]], table: dict[str, Any], assigned: Any = None) -> list[dict[str, Any]]:
    """Hits, oldest first: {harness, at, reached, window_minutes, resets_at, retries, turn, window}. `turn` is (harness, session, turn_id) of
    the request running at the hit, or None. `window` (None when the window length is unknown) is {start, end, requests, priced_requests,
    unpriced_requests, cost, top: [{turn, requests, cost, share}]}: the same provider's list-price cost in [resets_at - minutes, at] and
    the three costliest turns in it as a share of that cost (unattributed requests count in the cost, not in the ranking)."""
    assignment_records = records
    records, events = sorted(records, key=lambda r: r['ts']), sorted(events, key=lambda r: r['ts'])
    found = _collect_rejected_hits(events)
    series = sorted([*records, *(e for e in events if (e.get('quota') or {}).get('status') == 'event')], key=lambda r: r['ts'])
    _collect_rolling_hits(series, found)
    if not found:
        return []
    found.sort(key=lambda h: h['at'])
    _bind_hit_turns_and_windows(found, records, assignment_records, assigned, table)
    return found


class _WindowIndex:
    """Requests by (harness, canonical provider) in time order, built once for all hits: _fill used to rescan and re-parse the whole history
    for every hit (hits x requests). Each lookup returns the requests in [start, end] in `records` order with their cost computed once, so
    sums and tie-breaks are exactly those of the full scan."""
    def __init__(self, records: list[dict[str, Any]], table: dict[str, Any]) -> None:
        aliases = table.get('provider_aliases') or {}
        groups = {}
        for position, record in enumerate(records):
            if record.get('id_synthetic'):
                continue
            groups.setdefault((record['harness'], aliases.get(record.get('provider'), record.get('provider'))), []).append((prompts._t(record['ts']), position))
        self.records, self.table, self.cost, self.groups = records, table, {}, {}
        for key, rows in groups.items():
            rows.sort(key=lambda x: x[0])  # stable: equal times keep their order
            self.groups[key] = ([t for t, _ in rows], [p for _, p in rows])

    def between(self, harness: str, provider: str, start: datetime, end: datetime) -> list[Any]:
        found = self.groups.get((harness, provider))
        if not found:
            return []
        times, positions = found
        chosen = sorted(positions[bisect_left(times, start):bisect_right(times, end)])
        out = []
        for position in chosen:
            record = self.records[position]
            if position not in self.cost:
                self.cost[position] = prompts._cost(record, self.table)
            out.append((record, self.cost[position]))
        return out


def _accum_fill_window(rows: list[Any], assigned: dict[int, Any]) -> tuple[dict[Any, list[Any]], int, int, float, bool]:
    turns, requests, priced, total, lower = {}, 0, 0, 0.0, False
    for record, cost in rows:
        requests += 1
        short = cost is None or not record.get('complete', True)
        lower = lower or short
        found = assigned.get(id(record))
        entry = turns.setdefault(tuple(found[:3]), [0.0, 0, 0, record['ts'], False]) if found else [0.0, 0, 0, record['ts'], False]
        entry[1] += 1
        entry[4] = entry[4] or short
        entry[3] = min(entry[3], record['ts'], key=prompts._t)
        if cost is not None:
            priced += 1
            total += cost
            entry[0] += cost
            entry[2] += 1
    return turns, requests, priced, total, lower


def _fill(hit: dict[str, Any], records: list[dict[str, Any]], assigned: dict[int, Any], table: dict[str, Any], index: _WindowIndex | None = None) -> dict[str, Any] | None:
    """What was seen in the window before a hit. Claude's 5-hour limit is a session block and its weekly limit resets at a fixed time, so the
    window is [resets_at - minutes, hit]. Codex windows are rolling ("rolling window duration" in its protocol) and the reset time moves,
    so the window is [hit - minutes, hit]."""
    resets, minutes, at = _iso(hit['resets_at']), hit['window_minutes'], _iso(hit['at'])
    rolling = hit.get('rolling')
    if (resets is None and not rolling) or not minutes or at is None:
        return None
    start = at - timedelta(minutes=minutes) if rolling else resets - timedelta(minutes=minutes)
    aliases = table.get('provider_aliases') or {}
    provider = aliases.get(PROVIDER.get(hit['harness']), PROVIDER.get(hit['harness']))
    idx = _WindowIndex(records, table) if index is None else index
    turns, requests, priced, total, lower = _accum_fill_window(idx.between(hit['harness'], provider, start, at), assigned)
    ranked = sorted(((k, v) for k, v in turns.items() if v[2]), key=lambda kv: (-kv[1][0], kv[0]))[:TOP]
    return dict(start=start.isoformat(), end=at.isoformat(), requests=requests, priced_requests=priced, unpriced_requests=requests - priced,
                cost=total if priced else None, lower_bound=lower,
                top=[dict(turn=k, requests=v[1], cost=v[0], share=v[0] / total if total > 0 else None, first_ts=v[3], lower_bound=v[4]) for k, v in ranked])


def hit_turns(hits: list[dict[str, Any]]) -> dict[Any, list[dict[str, Any]]]:
    """{(harness, session, turn_id): hit}: the first hit of each turn, for marking turn cards."""
    out = {}
    for hit in hits:
        if hit['turn'] and hit['turn'] not in out:
            out[hit['turn']] = hit
    return out


def limit_hit(hit: dict[str, Any]) -> dict[str, Any]:
    return dict(reached=hit['reached'], window_minutes=hit['window_minutes'], at=hit['at'])


def mark_turns(items: list[dict[str, Any]], hits: list[dict[str, Any]]) -> None:
    """Add `limit_hit` to each ranked turn (dict with harness, session, turn_id) that hit a limit; others are left untouched."""
    turns = hit_turns(hits)
    for item in items:
        hit = turns.get((item['harness'], item['session'], item['turn_id']))
        if hit:
            item['limit_hit'] = limit_hit(hit)
    return items


def badge(hit: dict[str, Any]) -> str:
    """English words for a turn card: names the window by its length."""
    name = label(hit['window_minutes'], hit['reached'])
    return {'five_hour': 'Hit the 5-hour limit', 'weekly': 'Hit the weekly limit'}.get(name) or (f'Hit a limit ({name})' if name and name != 'window_full' else 'Hit a limit')


def scope_hits(hits: list[dict[str, Any]], records: list[dict[str, Any]], harness: str | None = None, start: datetime | None = None, end: datetime | None = None, project: str | None = None, session: str | None = None, turn: str | None = None, model: str | None = None, effort: str | None = None, provider: str | None = None, agent: str | None = None, universe: Any = None, assigned: Any = None, provider_aliases: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Hits that belong to a filtered report: the hit's harness and time must match the harness and start/end filters. With a project, session,
    turn, model, effort, provider or agent filter a hit is kept when its turn is among the filtered `records`' turns or when the hit's own row
    (a rejection has no usage record) matches every given filter; `universe` is the whole history's usage, the basis of the hits' turns. The hits themselves are computed over the whole history first."""
    aliases = provider_aliases or {}
    norm_provider = aliases.get(provider, provider) if provider is not None else None
    given = {'project_id': project, 'turn_id': turn, 'model': model, 'effort': effort, 'provider': norm_provider, 'agent': agent}
    given = {k: v for k, v in given.items() if v is not None}
    prefix = None
    if isinstance(session, str):
        head, separator, rest = session.partition(':')
        if separator and head in harnesses.NAMES:
            prefix, session = head, rest
    if prefix is not None and harness is not None and prefix != harness:
        return []  # as History.records: a session prefix that contradicts the harness filter selects nothing
    harness = harness or prefix
    if session is not None:
        given['session'] = session
    turns = None
    if given:
        # Hits carry rolled-up turn identities, so map the filtered records through the same whole-history assignment.
        everything = universe if universe is not None else records
        found = {prompts.ident(r): a for r, a in zip(everything, prompts.assign_prompts(everything) if assigned is None else assigned)}
        turns = {tuple(found[prompts.ident(r)][:3]) if found.get(prompts.ident(r)) else (r['harness'], r['session'], r.get('turn_id')) for r in records}
    out = []
    for hit in hits:
        at = prompts._t(hit['at'])
        if not ((harness is None or hit['harness'] == harness) and (start is None or at >= start) and (end is None or at < end)):
            continue
        if turns is not None and hit['turn'] not in turns and any((aliases.get((hit.get('scope') or {}).get(k), (hit.get('scope') or {}).get(k)) if k == 'provider' else (hit.get('scope') or {}).get(k)) != v for k, v in given.items()):
            continue
        out.append(hit)
    return out
