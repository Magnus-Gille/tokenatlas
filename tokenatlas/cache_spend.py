"""Explain cache spend (TOKEN-27): which cache writes were full re-caches, why, what they cost, and what a different cache TTL would have cost.

Everything is computed from the saved observations and the price table: no model, no interpretation. Costs are list-price USD
estimates; a request without a complete price is counted, never guessed. Claude requests carry the 5m/1h cache-write split;
other harnesses are reported as not applicable (their logs have no comparable TTL).

Heuristic (documented in the README):
  * A *full re-cache* is a request whose cache write is at least `min_write` tokens and at least `share` of its input
    (fresh + cache read + cache write): the prefix was rewritten instead of read.
  * Its cause, first match wins: cold_start (first request of the thread), idle_over_1h (more than an hour since the thread's
    previous request: every TTL had expired), idle_5m_to_1h (more than 5 minutes, and the previous request wrote only
    5-minute cache), model_switch, effort_switch, speed_switch, other (compaction, edited prefix, ...). A pause beats a switch
    because a switch usually follows a pause and the cache was gone either way.
  * A thread is a session plus agent, so subagents are separate prefixes. The gap is between the recorded times of
    consecutive requests of the thread (the time a request finished), so it is approximate by one response time.
  * When a scope (`counted`) is given, a request whose previous request is outside it gets the cause `unknown`, and the TTL what-if
    ignores out-of-scope requests: a pause, a switch or a cached context size would reveal when an excluded request happened or how big
    it was. That an earlier request exists is not hidden (the cause is not `cold_start`).
"""
from collections import defaultdict

from tokenatlas import harnesses, insights, pricing, prompts

SCHEMA = 1
MIN_WRITE, SHARE = 5000, 0.5
FIVE, HOUR = 300, 3600
IMPLICIT_IDLE = 180
IMPLICIT_DROP_RATIO = 0.2
CAUSES = ('cold_start', 'idle_over_1h', 'idle_5m_to_1h', 'model_switch', 'effort_switch', 'speed_switch', 'other', 'unknown')
IMPLICIT_CAUSES = ('idle_gap', 'model_switch', 'mid_turn_eviction', 'unknown')
IDLE = ('idle_over_1h', 'idle_5m_to_1h')
# Human labels for the causes (the JSON keeps the stable key; `label` is what a person reads).
CAUSE_LABELS = {
    'cold_start': 'cold start (first request of the thread)',
    'idle_over_1h': 'idle gap, over 1 h',
    'idle_5m_to_1h': 'idle gap, 5 min to 1 h',
    'model_switch': 'model switch',
    'effort_switch': 'effort switch',
    'speed_switch': 'speed switch',
    'other': 'other (compaction, edited prefix, ...)',
    'unknown': 'unknown (previous request outside the scope)',
    'idle_gap': 'idle gap, 3 min or more',
    'mid_turn_eviction': 'mid-turn cache eviction',
}
NOT_APPLICABLE_REASON = {
    'none': 'no comparable cache accounting in its logs (no cache-write TTL, no implicit-cache drop signal), so no cache analysis is made',
}


def cause_label(cause):
    return CAUSE_LABELS.get(cause, cause.replace('_', ' '))


CACHE_MODEL_LABEL = {'explicit_ttl': 'explicit 5m/1h cache', 'implicit': 'implicit cache', 'none': 'no cache counters'}


def _harness_cache_entry(name, mine, excluded, causes_by_harness):
    model = harnesses.HARNESSES[name]['cache_model']
    analysed = model in ('explicit_ttl', 'implicit')
    entry = dict(harness=name, label=harnesses.HARNESSES[name]['label'], cache_model=model,
                 status='analysed' if analysed else 'not_applicable',
                 reason=None if analysed else NOT_APPLICABLE_REASON['none'],
                 requests=len(mine), excluded_ambiguous_requests=excluded,
                 cache_read_tokens=sum(_int((r.get('tokens') or {}).get('cache_read')) for r in mine),
                 cache_write_tokens=sum(_int((r.get('tokens') or {}).get('cache_write')) for r in mine))
    if analysed:
        entry['recache_requests'] = causes_by_harness.get(name, 0)
        entry['analysis'] = 'ttl_what_if' if model == 'explicit_ttl' else 'implicit_cache'
    return entry


def _by_harness(records, inside, causes_by_harness):
    """One entry per harness: its cache model (from the capability registry), whether `cache` analysed it and why not, and what it logged
    in the window. `analysed` harnesses carry the requests and re-caches counted; the others only their request and cache counters."""
    wanted = set(harnesses.NAMES)
    kept, ambiguous = defaultdict(list), defaultdict(int)  # one pass over the history for every harness (TOKEN-204); the order within a harness is unchanged
    for r in records:
        name = r['harness']
        if name in wanted and inside(r):
            if r.get('id_synthetic'):
                ambiguous[name] += 1
            else:
                kept[name].append(r)
    return [_harness_cache_entry(name, kept.get(name, []), ambiguous.get(name, 0), causes_by_harness) for name in harnesses.NAMES]


def _int(value):
    return value if isinstance(value, int) and value > 0 else 0


def _split(record, key):
    return _int(((record.get('raw_usage') or {}).get('cache_creation') or {}).get(key))


def _speed(record):
    return (record.get('tariff') or {}).get('speed')


def _differs(a, b):
    """Two known values that differ: a missing value is no evidence of a switch."""
    return a is not None and b is not None and a != b


def classify(record, previous, gap, min_write=MIN_WRITE, share=SHARE):
    """The cause of a full re-cache, None when the request is not one (or its counters are incomplete). `previous` is the
    thread's previous request or None."""
    tokens = record['tokens']
    if any(tokens.get(k) is None for k in ('fresh_input', 'cache_read', 'cache_write')):
        return None  # an unknown counter is not 0: the write share cannot be judged
    write = _int(tokens['cache_write'])
    total = _int(tokens['fresh_input']) + _int(tokens['cache_read']) + write
    if write < min_write or write < share * total:
        return None
    if previous is None:
        return 'cold_start'
    if gap > HOUR:
        return 'idle_over_1h'
    if gap > FIVE and _split(previous, 'ephemeral_5m_input_tokens') and not _split(previous, 'ephemeral_1h_input_tokens'):
        return 'idle_5m_to_1h'
    if _differs(record.get('model'), previous.get('model')):
        return 'model_switch'
    if _differs(record.get('effort'), previous.get('effort')):
        return 'effort_switch'
    if _differs(_speed(record), _speed(previous)):
        return 'speed_switch'
    return 'other'


def _threads(records):
    threads = defaultdict(list)
    for r in records:
        threads[(r['harness'], r['session'], r.get('agent') or 'main')].append((prompts._t(r['ts']), r))
    for rows in threads.values():
        rows.sort(key=lambda x: x[0])
    return threads


def _rates(record, table):
    """[input, write 5m, write 1h, read, output] USD per token, or None when any cache rate is missing (never read as 0)."""
    _, entry = pricing._find(table, record.get('provider'), record.get('model'))
    if entry is None or any(entry.get(k) is None for k in ('cache_write_5m', 'cache_write_1h', 'cache_read')):
        return None
    return pricing.unit_prices(record, table)


def _implicit_rates(record, table):
    """(input_per_token, cache_read_per_token) in USD per token, or None when either rate is missing or non-USD."""
    early, r = pricing._rates(record, table)
    if early is not None:
        if early['status'] == 'free' and early.get('currency') in (None, 'USD'):
            return 0.0, 0.0
        return None
    if r['currency'] != 'USD':
        return None
    p, m = r['prices'], r['multiplier']
    if p.get('input') is None or p.get('cache_read') is None:
        return None
    return p['input'] * m / 1e6, p['cache_read'] * m / 1e6


def _input_tokens(record):
    """Total input tokens (fresh + cache_read + cache_write), or None when any input counter is unknown."""
    tokens = record['tokens']
    if any(tokens.get(k) is None for k in ('fresh_input', 'cache_read', 'cache_write')):
        return None
    return _int(tokens['fresh_input']) + _int(tokens['cache_read']) + _int(tokens['cache_write'])


def _is_implicit_context_skip(record):
    """Auxiliary checkpoints and zero-token limit events do not carry conversation prefix context."""
    if record.get('model') == 'antigravity-checkpoint':
        return True
    tokens = record.get('tokens') or {}
    if record.get('limit_event') and _int(tokens.get('fresh_input')) == 0 and _int(tokens.get('cache_read')) == 0 and _int(tokens.get('output')) == 0:
        return True
    return False


def classify_implicit(record, previous, gap, min_write=MIN_WRITE, share=SHARE):
    """(cause, lost_tokens) for an implicit-caching re-cache (e.g. Antigravity/Gemini where cache_write == 0 and
    dropped cache is billed as fresh_input), or (None, 0) when the request is not one."""
    if previous is None:
        return None, 0
    prev_input = _input_tokens(previous)
    current_input = _input_tokens(record)
    if prev_input is None or current_input is None:
        return None, 0
    fresh = _int(record['tokens']['fresh_input'])
    read = _int(record['tokens']['cache_read'])
    if prev_input < min_write or read >= IMPLICIT_DROP_RATIO * prev_input or fresh < min_write or fresh < share * current_input:
        return None, 0
    lost = min(prev_input - read, fresh)
    if lost <= 0:
        return None, 0
    if _differs(record.get('model'), previous.get('model')):
        return 'model_switch', lost
    if gap >= IMPLICIT_IDLE:
        return 'idle_gap', lost
    return 'mid_turn_eviction', lost


def _analyze_implicit(records, table, inside, scoped, min_write, share, top, memo, private, keep_ids):
    """Implicit-caching cache-drop analysis for Antigravity (Gemini): no 5m/1h TTL what-if is invented."""
    antigravity = [r for r in records if r['harness'] == 'antigravity' and not r.get('id_synthetic')]
    excluded = sum(1 for r in records if r['harness'] == 'antigravity' and r.get('id_synthetic') and inside(r))
    causes = {c: dict(requests=0, lost_tokens=0, penalty_cost_usd=0.0, unpriced_requests=0) for c in IMPLICIT_CAUSES}
    by_model = defaultdict(lambda: defaultdict(float))
    model_priced = defaultdict(int)
    model_tokens = defaultdict(int)
    model_requests = defaultdict(int)
    sessions = defaultdict(lambda: dict(recaches=0, lost_tokens=0, penalty_cost_usd=0.0, unpriced=0, longest_gap=0.0))
    total_cost = 0.0
    priced_requests = unpriced_requests = requests_in_window = 0
    for (harness, session, agent), rows in _threads(antigravity).items():
        previous = previous_when = None
        for when, r in rows:
            if not scoped(r):
                continue
            kept = inside(r)
            if _is_implicit_context_skip(r):
                continue
            gap = (when - previous_when).total_seconds() if previous_when else 0.0
            cause, lost = classify_implicit(r, previous, gap, min_write, share)
            if kept:
                _, _, cost, _ = insights.memo_row(r, table, memo)
                requests_in_window += 1
                if cost is None:
                    unpriced_requests += 1
                else:
                    priced_requests += 1
                    total_cost += cost
            if kept and cause:
                rates = _implicit_rates(r, table)
                penalty = max(0.0, lost * (rates[0] - rates[1])) if rates is not None else None
                entry = causes[cause]
                entry['requests'] += 1
                entry['lost_tokens'] += lost
                mkey = (harness, r.get('model') or 'unknown')
                model_tokens[mkey] += lost
                model_requests[mkey] += 1
                if penalty is None:
                    entry['unpriced_requests'] += 1
                else:
                    entry['penalty_cost_usd'] += penalty
                    model_priced[mkey] += 1
                    by_model[mkey][cause] += penalty
                s = sessions[(harness, session)]
                s['recaches'] += 1
                s['lost_tokens'] += lost
                s['longest_gap'] = max(s['longest_gap'], gap)
                if penalty is None:
                    s['unpriced'] += 1
                else:
                    s['penalty_cost_usd'] += penalty
                s.setdefault('project', r.get('project_label'))
            if _input_tokens(r) is not None:
                previous, previous_when = r, when
    ranked = sorted(sessions.items(), key=lambda kv: (-kv[1]['penalty_cost_usd'], -kv[1]['lost_tokens'], kv[0]))[:top]
    unpriced_only = [c for c in causes.values() if c['requests'] and c['requests'] <= c['unpriced_requests']]
    total_recaches = sum(c['requests'] for c in causes.values())
    total_lost = sum(c['lost_tokens'] for c in causes.values())
    penalty_total = None if unpriced_only and len(unpriced_only) == sum(1 for c in causes.values() if c['requests']) else sum(c['penalty_cost_usd'] for c in causes.values() if c not in unpriced_only)
    for c in unpriced_only:
        c['penalty_cost_usd'] = None
    return {
        'assumptions': [
            'List-price penalty estimates from the price table: lost cached tokens × (input unit rate − cache-read unit rate).',
            f'An implicit re-cache is a follow-up request after a prior context of at least {min_write:,} tokens where cache_read drops below {IMPLICIT_DROP_RATIO:.0%} of prior input and fresh_input is at least {min_write:,} tokens and {share:.0%} of current input.',
            f'Cause precedence: model switch, idle gap (≥ {IMPLICIT_IDLE}s / 3 min), mid-turn eviction.',
            'No 5-minute vs 1-hour TTL what-if is computed for Antigravity because Gemini uses implicit caching.',
        ],
        'applicable': {
            'harness': 'antigravity',
            'requests': requests_in_window,
            'excluded_ambiguous_requests': excluded,
            'priced_requests': priced_requests,
            'unpriced_requests': unpriced_requests,
        },
        'total_cost_usd': total_cost if priced_requests else None,
        'recache_requests': total_recaches,
        'lost_tokens': total_lost,
        'penalty_cost_usd': penalty_total,
        'recache_cost_usd': penalty_total,  # same key as the Claude block
        'causes': [
            dict(
                cause=c,
                label=cause_label(c),
                share_of_penalty_cost=(v['penalty_cost_usd'] / penalty_total) if penalty_total and v['penalty_cost_usd'] is not None else None,
                cost_usd=v['penalty_cost_usd'],
                share_of_cost=(v['penalty_cost_usd'] / penalty_total) if penalty_total and v['penalty_cost_usd'] is not None else None,
                **v,
            )
            for c, v in causes.items()
        ],
        'by_model': [
            dict(
                harness=h,
                model=m,
                requests=model_requests[(h, m)],
                lost_tokens=t,
                penalty_cost_usd=sum(by_model[(h, m)].values()) if model_priced[(h, m)] else None,
                cost_usd=sum(by_model[(h, m)].values()) if model_priced[(h, m)] else None,
                causes=dict(by_model[(h, m)]),
            )
            for (h, m), t in sorted(model_tokens.items(), key=lambda kv: (-sum(by_model[kv[0]].values()), -kv[1], kv[0]))
        ],
        'sessions': [
            dict(
                harness=h,
                session=str(s)[:8],
                **({'session_id': str(s)} if keep_ids else {}),
                recaches=v['recaches'],
                lost_tokens=v['lost_tokens'],
                penalty_cost_usd=None if v['recaches'] and v['recaches'] <= v['unpriced'] else v['penalty_cost_usd'],
                cost_usd=None if v['recaches'] and v['recaches'] <= v['unpriced'] else v['penalty_cost_usd'],
                unpriced_requests=v['unpriced'],
                longest_gap_minutes=round(v['longest_gap'] / 60, 1),
                **({'project': v.get('project')} if private else {}),
            )
            for (h, s), v in ranked
        ],
    }


def _observed_ttl(record, known):
    """The TTL of the thread's cache: 1 hour when the request wrote any 1-hour cache, 5 minutes when it wrote only 5-minute cache.
    A request without a write (or without split data) keeps `known`, the last TTL seen in the thread, None when never seen."""
    if _split(record, 'ephemeral_1h_input_tokens'):
        return HOUR
    return FIVE if _split(record, 'ephemeral_5m_input_tokens') else known


def _what_if(rows, table, inside, scoped=lambda r: True):
    """(costs by TTL, priced, unpriced) replaying the thread's gaps under a 5-minute and a 1-hour cache-write TTL, for requests in `inside`.

    The cached context of a request is its cache read plus its cache write. Within the TTL the previous request's context is read
    and only the growth is written; after the TTL or when the model changed, the whole context is written again. A smaller read than
    the previous context (a miss or partial hit) is evidence of a changed prefix only while the thread's observed TTL had not expired; after
    an expiry the logs cannot tell, so the longer TTL is credited the full hit (its figure is a lower bound there).
    A request outside `scoped` is no context at all: a scoped report must not depend on (and so reveal) it."""
    costs, priced, unpriced = {FIVE: 0.0, HOUR: 0.0}, 0, 0
    previous = known = None
    for when, r in rows:
        tokens = r['tokens']
        context = _int(tokens.get('cache_read')) + _int(tokens.get('cache_write'))
        if not scoped(r):
            continue
        if inside(r):
            rates = _rates(r, table)
            if rates is None or any(tokens.get(k) is None for k in ('cache_read', 'cache_write')):
                unpriced += 1
            else:
                priced += 1
                _, write5, write1, read, _ = rates
                gap = (when - previous[0]).total_seconds() if previous else 0.0
                # A read below the previous context only counts as evidence (prefix really missed or partly changed) when the
                # observed TTL had not expired; after an expiry the logs cannot tell, so the longer TTL is credited the full hit.
                evidence = previous is not None and not (known is not None and gap > known)
                for ttl, write in ((FIVE, write5), (HOUR, write1)):
                    if previous is None or _differs(r.get('model'), previous[1].get('model')) or gap > ttl:
                        written, reread = context, 0
                    else:
                        reread = min(previous[2], context)
                        if evidence:
                            reread = min(reread, _int(tokens.get('cache_read')))
                        written = context - reread
                    costs[ttl] += written * write + reread * read
        known = _observed_ttl(r, known)
        previous = (when, r, context)
    return costs, priced, unpriced


def analyze(records, table, start=None, end=None, min_write=MIN_WRITE, share=SHARE, top=10, memo=None, private=False, counted=None, keep_ids=False):
    """The `tokenatlas cache` result for the requests in [start, end). `counted` (a set of prompts.ident values) limits what is counted while threads are still built from every record."""
    memo = {} if memo is None else memo
    def inside(r):
        return ((start is None or prompts._t(r['ts']) >= start) and (end is None or prompts._t(r['ts']) < end)
                and (counted is None or prompts.ident(r) in counted))
    # Threads are built from the whole history: the request before the window is context for the first one inside it.
    claude = [r for r in records if r['harness'] == 'claude' and not r.get('id_synthetic')]  # ambiguous identities are left out, as in budget
    excluded = sum(1 for r in records if r['harness'] == 'claude' and r.get('id_synthetic') and inside(r))
    other_writes = sum(1 for r in records if r['harness'] != 'claude' and inside(r) and _int(r['tokens'].get('cache_write')))
    causes = {c: dict(requests=0, write_tokens=0, cost_usd=0.0, unpriced_requests=0) for c in CAUSES}
    by_model = defaultdict(lambda: defaultdict(float))
    model_priced = defaultdict(int)
    sessions = defaultdict(lambda: dict(recaches=0, write_tokens=0, cost_usd=0.0, unpriced=0, longest_gap=0.0))
    whatif = {FIVE: 0.0, HOUR: 0.0}
    whatif_priced = whatif_unpriced = 0
    total_cost = write_cost = 0.0
    priced_requests = unpriced_requests = requests_in_window = 0
    model_tokens = defaultdict(int)
    for (harness, session, agent), rows in _threads(claude).items():
        costs, n_priced, n_unpriced = _what_if(rows, table, inside, lambda r: counted is None or prompts.ident(r) in counted)
        for ttl in whatif:
            whatif[ttl] += costs[ttl]
        whatif_priced += n_priced
        whatif_unpriced += n_unpriced
        previous = previous_when = None
        for when, r in rows:
            gap = (when - previous_when).total_seconds() if previous_when else 0.0
            cause = classify(r, previous, gap, min_write, share)
            kept = inside(r)
            if cause and counted is not None and previous is not None and prompts.ident(previous) not in counted:
                cause = 'unknown'  # attribution would rest on a request outside the scope
            if kept:
                _, res, cost, _tier = insights.memo_row(r, table, memo)
                part = res['parts'].get('cache_write') if cost is not None else None  # one USD-eligibility rule for every total
                requests_in_window += 1
                if cost is None:
                    unpriced_requests += 1
                else:
                    priced_requests += 1
                    total_cost += cost
                    write_cost += part or 0.0
            if kept and cause:
                entry = causes[cause]
                entry['requests'] += 1
                entry['write_tokens'] += _int(r['tokens'].get('cache_write'))
                model_tokens[(harness, r.get('model') or 'unknown')] += _int(r['tokens'].get('cache_write'))
                if part is None:
                    entry['unpriced_requests'] += 1
                else:
                    entry['cost_usd'] += part
                    model_priced[(harness, r.get('model') or 'unknown')] += 1
                    by_model[(harness, r.get('model') or 'unknown')][cause] += part
                if cause in IDLE:
                    s = sessions[(harness, session)]
                    s['recaches'] += 1
                    s['write_tokens'] += _int(r['tokens'].get('cache_write'))
                    s['longest_gap'] = max(s['longest_gap'], gap)
                    if part is None:
                        s['unpriced'] += 1
                    else:
                        s['cost_usd'] += part
                    s.setdefault('project', r.get('project_label'))
            previous, previous_when = r, when
    ranked = sorted(sessions.items(), key=lambda kv: (-kv[1]['cost_usd'], -kv[1]['write_tokens'], kv[0]))[:top]
    # A sum over nothing priced is unknown, not $0.00: report None unless at least one request has a price.
    unpriced_only = [c for c in causes.values() if c['requests'] and c['requests'] <= c['unpriced_requests']]
    recached = None if unpriced_only and len(unpriced_only) == sum(1 for c in causes.values() if c['requests']) else sum(c['cost_usd'] for c in causes.values() if c not in unpriced_only)
    for c in unpriced_only:
        c['cost_usd'] = None
    saving = whatif[FIVE] - whatif[HOUR]
    scoped = lambda r: counted is None or prompts.ident(r) in counted
    implicit = _analyze_implicit(records, table, inside, scoped, min_write, share, top, memo, private, keep_ids)
    return {
        'schema': SCHEMA,
        'provenance': 'computed',
        'assumptions': ['List-price estimates from the price table, not billed amounts.',
                        f'A full re-cache is a cache write of at least {min_write:,} tokens that is at least {share:.0%} of the request input.',
                        'Cause precedence: cold start, idle over 1 hour, idle over 5 minutes after a 5-minute write, model, effort, speed switch, other.',
                        'A thread is a session plus agent; gaps are between the recorded times of consecutive requests.'],
        'window': {'start': start.isoformat() if start else None, 'end': end.isoformat() if end else None},
        'applicable': {'harness': 'claude', 'requests': requests_in_window, 'excluded_ambiguous_requests': excluded, 'priced_requests': priced_requests, 'unpriced_requests': unpriced_requests,
                       'not_applicable_requests_with_cache_writes': other_writes},
        'cache_write_cost_usd': write_cost if priced_requests else None, 'total_cost_usd': total_cost if priced_requests else None,
        'cache_write_share': (write_cost / total_cost) if priced_requests and total_cost else None,
        'recache_cost_usd': recached,
        'recache_requests': sum(c['requests'] for c in causes.values()),
        'causes': [dict(cause=c, label=cause_label(c), share_of_write_cost=(v['cost_usd'] / write_cost) if write_cost and v['cost_usd'] is not None else None,
                        share_of_cost=(v['cost_usd'] / write_cost) if write_cost and v['cost_usd'] is not None else None, **v) for c, v in causes.items()],
        'by_model': [dict(harness=h, model=m, write_tokens=t, cost_usd=sum(by_model[(h, m)].values()) if model_priced[(h, m)] else None, causes=dict(by_model[(h, m)])) for (h, m), t in sorted(model_tokens.items(), key=lambda kv: (-sum(by_model[kv[0]].values()), -kv[1], kv[0]))],
        'resume_tax': [dict(harness=h, session=str(s)[:8], **({'session_id': str(s)} if keep_ids else {}), recaches=v['recaches'], write_tokens=v['write_tokens'], cost_usd=None if v['recaches'] and v['recaches'] <= v['unpriced'] else v['cost_usd'],
                            unpriced_requests=v['unpriced'], longest_gap_hours=round(v['longest_gap'] / 3600, 1),
                            **({'project': v.get('project')} if private else {})) for (h, s), v in ranked],
        'ttl_what_if': {'priced_requests': whatif_priced, 'unpriced_requests': whatif_unpriced,
                        'cost_5m_usd': whatif[FIVE] if whatif_priced else None, 'cost_1h_usd': whatif[HOUR] if whatif_priced else None,
                        'saving_1h_vs_5m_usd': saving if whatif_priced else None,
                        'cheaper': None if not whatif_priced else ('1h' if saving > 1e-9 else '5m' if saving < -1e-9 else 'equal'),
                        'note': 'Cache read and write cost of the same requests replayed under each TTL; output and fresh input are the same either way.'},
        'implicit_cache': implicit,
        'by_harness': _by_harness(records, inside, {'claude': sum(c['requests'] for c in causes.values()), 'antigravity': implicit['recache_requests']}),
    }


def _usd(x):
    return 'n/a' if x is None else f'${x:,.2f}'


def _render_implicit_text(imp):
    ia = imp['applicable']
    lines = ['Implicit cache drops (list-price penalty estimates, Antigravity requests)']
    lines.append(
        f"  Full implicit re-caches: {imp['recache_requests']:,} across {ia['requests']:,} requests; "
        f"{imp['lost_tokens']:,} lost cached tokens; estimated penalty {_usd(imp['penalty_cost_usd'])} "
        f"(total Antigravity cost {_usd(imp['total_cost_usd'])})."
    )
    if ia['unpriced_requests']:
        lines.append(f"  {ia['unpriced_requests']:,} Antigravity requests have no complete price and are left out of penalty/total costs.")
    if imp['recache_requests']:
        lines.append('  Implicit re-caches by cause:')
        for c in imp['causes']:
            if c['requests']:
                part = '' if c['share_of_penalty_cost'] is None else f"  {c['share_of_penalty_cost']:.0%} of penalty"
                lines.append(f"    {c['label']:<24} {c['requests']:>6,} requests  {c['lost_tokens']:>14,} lost tokens  {_usd(c['penalty_cost_usd']):>10}{part}")
        if imp['by_model']:
            lines.append('  Implicit re-caches by model:')
            for m in imp['by_model'][:5]:
                lines.append(f"    {m['harness']}:{m['model']}  {m['requests']:,} re-caches  {m['lost_tokens']:,} lost tokens  {_usd(m['penalty_cost_usd'])}")
        if imp['sessions']:
            lines.append('  Sessions with highest implicit cache-drop penalty:')
            for s in imp['sessions']:
                lines.append(
                    f"    {s['harness']}:{s['session']}  {s['recaches']} re-caches  {s['lost_tokens']:,} lost tokens  "
                    f"{_usd(s['penalty_cost_usd'])}  longest pause {s['longest_gap_minutes']} min"
                    + (f"  {s['project']}" if 'project' in s else '')
                )
    lines.append('  Note: Gemini uses implicit caching (no 5m/1h TTL choice); avoid mid-session model switches and long pauses (>3 min).')
    return lines


def _render_harnesses(result):
    rows = [h for h in result.get('by_harness') or () if h['requests']]
    if not rows:
        return []
    lines = ['', 'Cache model by harness']
    for h in rows:
        what = 'analysed' if h['status'] == 'analysed' else 'not applicable: ' + h['reason']
        lines.append(f"  {h['label']:<12} {CACHE_MODEL_LABEL.get(h['cache_model'], h['cache_model']):<22} {h['requests']:>8,} requests  cache read {h['cache_read_tokens']:,} / write {h['cache_write_tokens']:,} tokens  {what}")
    return lines


def render_text(result):
    return '\n'.join([_render_text(result)] + _render_harnesses(result))


def _render_text(result):
    a, w = result['applicable'], result['ttl_what_if']
    imp = result.get('implicit_cache') or {}
    imp_reqs = (imp.get('applicable') or {}).get('requests', 0)
    lines = []
    if not a['requests']:
        if imp_reqs:
            lines.extend(_render_implicit_text(imp))
            if a['not_applicable_requests_with_cache_writes']:
                lines.append(f"  Not applicable: {a['not_applicable_requests_with_cache_writes']:,} requests from other harnesses wrote cache; their logs have no comparable TTL.")
            return '\n'.join(lines)
        extra = f" {a['not_applicable_requests_with_cache_writes']:,} requests from other harnesses wrote cache; their logs have no comparable TTL." if a['not_applicable_requests_with_cache_writes'] else ''
        return 'Cache spend (list-price estimates, Claude requests)\n  No Claude requests in the window.' + extra
    lines.append('Cache spend (list-price estimates, Claude requests)')
    share = result['cache_write_share']
    lines.append(f"  Cache writes cost {_usd(result['cache_write_cost_usd'])}" + (f' ({share:.0%} of {_usd(result["total_cost_usd"])})' if share is not None else '')
                 + f"; full re-caches cost {_usd(result['recache_cost_usd'])}.")
    if a['unpriced_requests']:
        lines.append(f"  {a['unpriced_requests']:,} requests have no complete price and are left out of every cost.")
    lines.append('  Full re-caches by cause:')
    for c in result['causes']:
        if c['requests']:
            part = '' if c['share_of_write_cost'] is None else f"  {c['share_of_write_cost']:.0%} of write cost"
            lines.append(f"    {c['label']:<44} {c['requests']:>6,} requests  {c['write_tokens']:>14,} tokens  {_usd(c['cost_usd']):>10}{part}")
    if result['by_model']:
        lines.append('  Full re-caches by model:')
        for m in result['by_model'][:5]:
            lines.append(f"    {m['harness']}:{m['model']}  {m['write_tokens']:,} tokens  {_usd(m['cost_usd'])}")
    if result['resume_tax']:
        lines.append('  Resume tax (re-caches after an idle gap), most expensive sessions:')
        for s in result['resume_tax']:
            lines.append(f"    {s['harness']}:{s['session']}  {s['recaches']} re-caches  {_usd(s['cost_usd'])}  longest pause {s['longest_gap_hours']} h"
                         + (f"  {s['project']}" if 'project' in s else ''))
    if w['cheaper']:
        lines.append(f"  TTL what-if (cache read + write of the same requests): 5-minute {_usd(w['cost_5m_usd'])}, 1-hour {_usd(w['cost_1h_usd'])}; "
                     f"{'the 1-hour cache would have saved ' + _usd(w['saving_1h_vs_5m_usd']) if w['cheaper'] == '1h' else 'the 5-minute cache would have saved ' + _usd(-w['saving_1h_vs_5m_usd']) if w['cheaper'] == '5m' else 'no difference'}.")
    if a['not_applicable_requests_with_cache_writes']:
        lines.append(f"  Not applicable: {a['not_applicable_requests_with_cache_writes']:,} requests from other harnesses wrote cache; their logs have no comparable TTL.")
    lines.append('  What to do: start fresh or /compact before resuming after a long break, and avoid switching model mid-session.')
    if imp_reqs:
        lines.append('')
        lines.extend(_render_implicit_text(imp))
    return '\n'.join(lines)
