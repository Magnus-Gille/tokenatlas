"""Self-contained offline report with an allowlisted, pseudonymized data boundary."""
from __future__ import annotations
import base64
import gzip
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from tokenatlas import __version__, progress, shared
from tokenatlas import actions as actions_mod, activity as activity_mod, budget, cache_spend, outcomes as outcomes_mod, credits as credit_rates, energy, insights, limits, pricing, prompts, quota_history, quota_share, quota_status, usage as usage_mod, usage_profiles
from tokenatlas import harnesses
from tokenatlas.history import ALL_FIELDS
from tokenatlas.resume import resume_info

from tokenatlas import remote_state
from tokenatlas import subscriptions as subscription_plans

PUBLIC_NAMES = dict(
    provider=frozenset('anthropic openai openai-codex openrouter opencode berget google mistral'.split()),
    origin=frozenset(('cli', 'claude-desktop', 'claude-otel', 'remote_projects', 'sdk-cli', 'sdk-py', 'sdk-ts', 'codex-tui', 'codex_cli_rs',
                      'codex_exec', 'codex-cloud', 'Codex Desktop', 'codex_work_desktop', 'vscode',
                      'antigravity-app', 'antigravity-cli', 'antigravity-ide', 'antigravity-web',
                      'antigravity-sdk', 'antigravity', 'gemini-cli')),
    effort=frozenset('none minimal low medium high xhigh max ultra auto'.split()),
    harness=frozenset('claude codex pi opencode antigravity gemini'.split()),
    thread_kind=frozenset('main subagent automation'.split()),
    turn_confidence=frozenset('observed derived absent'.split()),
    speed=frozenset('standard fast'.split()),
    service_tier=frozenset('standard fast flex'.split()),
)
CONSERVATIVE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._: -]{0,120}')


def public_model_checker(*tables):
    """(provider, model) -> True only for an exact, known public identifier: the model (or one of its aliases) is an entry of the given rate
    tables (packaged prices.json, credits.json) for that provider, after each table's own provider_aliases. A family prefix proves nothing:
    a private suffix such as `claude-sonnet-4-6-acme-internal` is not a public identifier."""
    known = [({(e['provider'], name) for e in t.get('models', ()) for name in (e['model'], *(e.get('aliases') or ()))}, t.get('provider_aliases') or {})
             for t in tables]
    return lambda provider, model: isinstance(provider, str) and isinstance(model, str) and any((aliases.get(provider, provider), model) in names for names, aliases in known)


# Part of every report's identity (report_state), so a cached report built under an older redaction policy is never reused or throttled
# (`open`, `report --if-changed`, `--max-age`). Bump it with ANY change to what a shared report reveals or how it pseudonymizes.
# 1: model names are shown only when exact packaged public identifiers (#133).
# 2: public client labels, local-inference counts and public plan tiers are allowed (#146); work context remains private.
# 3: compact public cloud-reference rate cards are allowed for explicit local what-if comparisons.
# 4: canonical public speed and service-tier values are included in request analytics metadata.
# 5: canonical subscription plans are included in request rows and filters.
# 6: provider-reported Berget environmental estimates are included per request;
#    shared reports omit region and methodology strings.
# 7: Antigravity harness and public client origins (app, cli, ide, web, sdk) are allowed.
# 8: Gemini CLI harness and cloud/OTEL public origins (claude-otel, remote_projects, codex-cloud, gemini-cli) are allowed.
REDACTION_REVISION = 8
INSIGHT_DAYS = 30
MAX_QUOTA_WINDOWS = 12
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DICT_FIELDS = ('harness', 'provider', 'model', 'effort', 'thread_kind', 'origin', 'turn_confidence', 'plan', 'session',
               'parent_session', 'turn_id', 'agent', 'project_id', 'project_label', 'warnings')
WARNING_SEPARATOR = '\x1f'
LANGS = ('auto', 'sv', 'en')
# Language-neutral labels: \x01 + kind + optional zero-padded number (+ suffix), localized by the page. Kinds: p project,
# u unknown project, t turn, w warning. They only ever appear as dictionary entries, never per row.
CODES = {'Projekt': 'p', 'Tur': 't', 'Varning': 'w'}
UNKNOWN_PROJECT, PROJECT = '\x01u', '\x01p'


def _plan_public_names():
    return subscription_plans.PUBLIC_PLANS


def _record_key(record):
    return (record.get('provider'), record.get('harness'), record.get('machine'), record.get('id'), record.get('ts'))


def _annotate_records(records, universe, events=()):
    """Resolve plans over `universe`, then project those annotated copies onto `records`."""
    history = list(universe if universe is not None else records or ())
    annotated, events = subscription_plans.annotate_with_events(history, events)
    by_key = {_record_key(record): record for record in annotated}
    selected = [by_key.get(_record_key(record), record) for record in (records or ())]
    return selected, (annotated if universe is not None else selected), events


def encode_columns(rows):
    """Columnar payload: dictionaries plus integer index columns (`prompt` = prompt ordinal or null; `price` = index into
    `price_classes`, null when unpriced; `credit` = index into `credit_classes` (credit rates per 1M tokens), null when the row has no credit rate; the page computes each cost from the tokens, `cw1h` and the class's unit prices); ts is delta-coded epoch ms and `off`
    (minutes east of UTC, dictionary-coded) lets the page derive local date/hour/minute exactly as Python did."""
    def dictionary(values):
        table, index = {}, []
        for value in values:
            index.append(table.setdefault(value, len(table)))
        return list(table), index
    dicts, idx = {}, {}
    for key in DICT_FIELDS:
        values = ([WARNING_SEPARATOR.join('' if w is None else w for w in r['warnings']) for r in rows]
                  if key == 'warnings' else [r[key] for r in rows])
        dicts[key], idx[key] = dictionary(values)
    dicts['off'], idx['off'] = dictionary(r['off'] for r in rows)
    ms = [r['ms'] for r in rows]
    ids = [r['id'] for r in rows]
    credit_classes = {}  # [input, cached input, output] ChatGPT credits per 1M tokens -> class number (null `credit` = no rate)
    credit = [None if r['credit_rates'] is None else credit_classes.setdefault(tuple(r['credit_rates']), len(credit_classes)) for r in rows]
    classes = {}  # unit-price vector -> class number, in order of first appearance
    price = [None if r['unit_prices'] is None else classes.setdefault(tuple(r['unit_prices']), len(classes)) for r in rows]
    environments = []
    environment_rows = []
    for index, row in enumerate(rows):
        environment = row.get('environment')
        if environment:
            environment_rows.append(index)
            environments.append(environment)
    return dict(n=len(rows), dict=dicts, idx=idx, ts=[b - a for a, b in zip([0] + ms, ms)],
                id=ids, id_prefix='Observation ' if ids and all(isinstance(i, (int, type(None))) for i in ids) else None,
                tokens={k: [r['tokens'][k] for r in rows] for k in ALL_FIELDS},
                prompt=[r['prompt'] for r in rows], price=price, price_classes=[list(v) for v in classes], credit=credit, credit_classes=[list(v) for v in credit_classes],
                cw1h=[r['cw1h'] for r in rows], complete=[int(r['complete']) for r in rows], interrupted=[int(r['interrupted']) for r in rows], id_synthetic=[int(r['id_synthetic']) for r in rows],
                **({'environment': dict(rows=environment_rows, values=environments)} if environments else {}))


COVERAGE_FIELDS = ('observations', 'first_event', 'last_event', 'missing_source_files',
                   'incomplete_observations', 'unlinked_turns')
IMPORT_FIELDS = ('harness', 'status', 'files_seen', 'files_parsed', 'malformed_lines', 'partial_lines',
                 'read_errors', 'unparsed_usage_lines', 'schema_errors', 'stale_parser', 'last_success')


def coverage_key(source_status, redact=False):
    """Coverage subset embedded in a report, minus the volatile last_success timestamps."""
    key = {k: source_status.get(k) for k in COVERAGE_FIELDS}
    key['imports'] = [{k: imp.get(k) for k in IMPORT_FIELDS if k != 'last_success'}
                      for imp in source_status.get('imports', [])]
    key['files_by_harness'] = source_status.get('files_by_harness')
    key['remote_sync'] = [] if redact else remote_state.failing(source_status.get('remote_sync'))  # as in build_report: shared reports never show hosts
    cloud = source_status.get('cloud') or {}
    key['cloud'] = {k: cloud.get(k) for k in ('sessions', 'events', 'last_event_at', 'last_pull_at', 'incomplete')} if cloud else None
    return key


def report_state(revision, machine, spec, coverage, token=None, texts_hash=None, day=None, quota=None):
    """(identity, data) 32-hex pair. Identity: version, options, database, template and, for private reports, the embedded prompt previews; data: revision token, counter, coverage and, when given, the UTC day the rolling 30-day cost facts were computed for."""
    dump = lambda body: json.dumps(body, sort_keys=True, separators=(',', ':'))
    template = hashlib.sha256(Path(__file__).with_name('report_template.html').read_bytes()
                              + Path(__file__).with_name('report_i18n.json').read_bytes()
                              + Path(__file__).with_name('efficiency.js').read_bytes()).hexdigest()
    identity = dump({'format': 2, 'redaction': REDACTION_REVISION, 'version': __version__, 'spec': spec, 'machine': machine,
                     **({'prompt_texts': texts_hash} if texts_hash else {})})
    data = dump({'token': token, 'revision': int(revision), 'coverage': coverage, **({'insights_day': day} if day else {}), **({'quota': quota} if quota else {})})
    return tuple(hashlib.sha256(text.encode()).hexdigest()[:32] for text in (identity + template, data))


def _usage_code(kind, value):
    if not value:
        return None
    digest = hashlib.sha256(str(value).encode('utf-8', 'replace')).hexdigest()
    return f'{kind} {int(digest[:6], 16) % 1000 + 1:03d}'


def _usage_payload(records, rows, assigned, shown, prompt_texts, prompt_context, redact, profile, table):
    """Filter-following metadata for the work and client cards.

    Context and prompt text are already limited by prompt_store to its global
    top-k entries. This function only associates that retained material with
    report rows; it never reads source logs or extracts new text.
    """
    profile = profile or {}
    configured = profile.get('local_providers') or []
    clients = [usage_profiles.client_key(r.get('harness'), r.get('origin')) for r in records]
    local_rows = [i for i, r in enumerate(records)
                  if usage_profiles.is_local_provider(r.get('provider'), configured)
                  or pricing.is_local_provider(r.get('provider'), table)]
    cloud_references = pricing.reference_rate_card(table)
    if redact:
        public = public_model_checker(pricing.load_prices(), credit_rates.packaged())
        cloud_references = [r for r in cloud_references if r['provider'] in PUBLIC_NAMES['provider'] and public(r['provider'], r['model'])]
    safe_plan = lambda value, kind: value if not redact or value in _plan_public_names() else f'{kind} plan'
    plans, seen = [], set()
    for i, record in enumerate(records):
        quota = record.get('quota') or {}
        raw = (record.get('plan') if record.get('plan') not in (None, 'unknown') else quota.get('plan_type')) if record.get('harness') == 'codex' else None
        if not raw:
            continue
        plan = safe_plan(str(raw), 'Codex')
        key = ('codex', plan, 'snapshot')
        if key not in seen:
            plans.append(dict(harness='codex', plan=plan, source='snapshot', rows=[]))
            seen.add(key)
        next(x for x in plans if (x['harness'], x['plan'], x['source']) == key)['rows'].append(i)
    for harness, kind in (('claude', 'Claude'), ('antigravity', 'Antigravity')):
        manual = (profile.get('plans') or {}).get(harness)
        if manual:
            plans.append(dict(harness=harness, plan=safe_plan(manual, kind), source='manual',
                              rows=[i for i, r in enumerate(records) if r.get('harness') == harness]))

    plan_harnesses = [h for h in harnesses.NAMES if harnesses.HARNESSES[h]['plan_source'] != 'n/a']  # claude, codex, antigravity
    covered = {h: {i for p in plans if p['harness'] == h for i in p['rows']} for h in plan_harnesses}
    for harness in plan_harnesses:
        missing = [i for i, r in enumerate(records) if r.get('harness') == harness and i not in covered[harness]]
        if missing:
            plans.append(dict(harness=harness, plan='unknown', source='unknown', rows=missing))

    groups = {}
    for i, (record, row, found) in enumerate(zip(records, rows, assigned)):
        key = tuple(found[:3]) if found else None
        context = (prompt_context or {}).get(key) if key else None
        context = context if isinstance(context, dict) else {}
        raw_repo, raw_branch = context.get('repository'), context.get('branch')
        repo = raw_repo if not redact else _usage_code('repository', raw_repo)
        branch = raw_branch if not redact else _usage_code('branch', raw_branch)
        project = row.get('project_label') or UNKNOWN_PROJECT
        group_key = (project, repo or UNKNOWN_PROJECT, branch or UNKNOWN_PROJECT)
        group = groups.setdefault(group_key, dict(project=project, repository=repo, branch=branch, rows=[], turns=[], unknown=0))
        group['rows'].append(i)
        turn_key = key
        if key is None:
            group['unknown'] += 1
            continue
        turn_map = group.setdefault('_turn_map', {})
        if turn_key not in turn_map:
            text = (prompt_texts or {}).get(key) if key else None
            raw_title = context.get('title')
            title = raw_title or text or branch or raw_branch
            title = _usage_code('title', title) if redact else title
            # Keep a retained initiating prompt alongside a distinct stored
            # session title. Both values already come from the prompt store's
            # top-k boundary; this does not read source transcripts.
            prompt = text if text and raw_title and text != raw_title else None
            turn_map[turn_key] = dict(rows=[], title=title, prompt=prompt)
            group['turns'].append(turn_map[turn_key])
        turn_map[turn_key]['rows'].append(i)
    for group in groups.values():
        group.pop('_turn_map', None)
    return dict(source_keys=clients, local_rows=local_rows, cloud_references=cloud_references, plans=plans, groups=list(groups.values()))


MERGE_MS = 60 * 1000  # requests merge within one local minute: the page's finest time grain, so every chart and bucket stays exact


def _shallow(report):
    """A copy of the report whose containers compact_rows rewrites are new objects (the caller's payload is left as it was)."""
    out = dict(report)
    c = out['columns'] = dict(report['columns'])
    c['idx'], c['tokens'] = dict(c['idx']), dict(c['tokens'])
    if isinstance(c.get('environment'), dict):
        c['environment'] = dict(c['environment'])
    if isinstance(report.get('usage'), dict):
        u = out['usage'] = dict(report['usage'])
        u['plans'] = [dict(p) for p in u.get('plans') or ()]
        u['groups'] = [dict(g, turns=[dict(t) for t in g.get('turns') or ()]) for g in u.get('groups') or ()]
    if isinstance(report.get('analytics_metadata'), dict):
        m = out['analytics_metadata'] = dict(report['analytics_metadata'])
        if isinstance(m.get('request_meta'), dict):
            m['request_meta'] = dict(m['request_meta'], idx=dict(m['request_meta'].get('idx') or {}))
        if isinstance(m.get('efficiency'), dict):
            m['efficiency'] = dict(m['efficiency'])
    return out


def compact_rows(report):
    """Merge the requests of one turn in one local minute that agree on every field the page filters, prices or lists them by (TOKEN-188).

    The page carries one row per group with `n` (requests) and `span` (ms from its first to its last request); its `inflate` gives each
    group back n rows that share the group's token sums (whole tokens, the remainder on the first rows) and spread its time span, before
    anything else reads the data. Totals, costs, counts, filters, the day, hour and minute series and every per-turn figure are therefore exact;
    within one turn-minute the per-request split is an even one, and request ids are not carried. Every row-index list in the payload
    (`usage.local_rows`, plan and work rows, environment rows) is rewritten to group indexes; membership is part of the merge key, so a
    group is always wholly in or out of a list."""
    report = _shallow(report)
    c = report['columns']
    n = c['n']
    if not n:
        c.update(requests=[], span=[], id=[], id_prefix=None)
        return report
    usage = report.get('usage') or {}
    meta = report.get('analytics_metadata') or {}
    request_meta = (meta.get('request_meta') or {}).get('idx') or {}
    efficiency = meta.get('efficiency') or {}
    lists = []  # (holder dict, key) of every row-index list
    if isinstance(usage.get('local_rows'), list):
        lists.append((usage, 'local_rows'))
    for plan in usage.get('plans') or ():
        lists.append((plan, 'rows'))
    for group in usage.get('groups') or ():
        lists.append((group, 'rows'))
        for turn in group.get('turns') or ():
            lists.append((turn, 'rows'))
    member = [[] for _ in range(n)]
    for number, (holder, key) in enumerate(lists):
        for i in holder[key]:
            member[i].append(number)
    environment = c.get('environment') or {}
    own = set(environment.get('rows') or ())  # a Berget estimate is per request: never merged
    ms, now = [], 0
    for delta in c['ts']:
        now += delta
        ms.append(now)
    offsets = c['dict']['off']
    ROW_COLUMNS = [k for k in ('prompt', 'price', 'credit', 'complete', 'interrupted', 'id_synthetic') if isinstance(c.get(k), list)]
    per_row = [c['idx'][k] for k in c['idx'] if k != 'off'] + [c[k] for k in ROW_COLUMNS]
    per_row += [v for v in request_meta.values() if isinstance(v, list)] + [v for v in efficiency.values() if isinstance(v, list) and len(v) == n]
    if isinstance(usage.get('source_keys'), list):
        per_row.append(usage['source_keys'])
    tokens = c['tokens']
    fields = list(tokens)
    groups, order, of = {}, [], [0] * n
    for i in range(n):
        off = offsets[c['idx']['off'][i]]
        key = (i,) if i in own else (
            c['idx']['off'][i], (ms[i] + off * 60000) // MERGE_MS, tuple(column[i] for column in per_row),
            tuple(tokens[f][i] is None for f in fields), tuple(member[i]))
        g = groups.get(key)
        if g is None:
            g = groups[key] = len(order)
            order.append(i)
        of[i] = g
    count = len(order)
    sizes, first, last = [0] * count, [None] * count, [0] * count
    sums = {f: [None if tokens[f][i] is None else 0 for i in order] for f in fields}
    cw1h, zeros = [0] * count, [0] * n
    for i in range(n):
        g = of[i]
        sizes[g] += 1
        if first[g] is None:
            first[g] = ms[i]
        last[g] = ms[i]
        for f in fields:
            v = tokens[f][i]
            if v is not None:
                sums[f][g] += v
        cw1h[g] += (c.get('cw1h') or zeros)[i] or 0
    pick = lambda column: [column[i] for i in order]
    starts = first
    c['ts'] = [b - a for a, b in zip([0] + starts, starts)]
    c['span'] = [b - a for a, b in zip(first, last)]
    c['n'] = count  # rows in the arrays; the page's inflate turns them back into sum(requests) rows
    c['requests'] = sizes
    c['id'] = []
    c['id_prefix'] = None
    for k in list(c['idx']):
        c['idx'][k] = pick(c['idx'][k])
    for k in ROW_COLUMNS:
        c[k] = pick(c[k])
    c['cw1h'] = cw1h
    c['tokens'] = sums
    for k, v in list(request_meta.items()):
        if isinstance(v, list):
            request_meta[k] = pick(v)
    for k, v in list(efficiency.items()):
        if isinstance(v, list) and len(v) == n:
            efficiency[k] = pick(v)
    if isinstance(usage.get('source_keys'), list):
        usage['source_keys'] = pick(usage['source_keys'])
    for holder, key in lists:
        seen, out = set(), []
        for i in holder[key]:
            if of[i] not in seen:
                seen.add(of[i])
                out.append(of[i])
        holder[key] = out
    if environment.get('rows'):
        environment['rows'] = [of[i] for i in environment['rows']]
    return report


def inflate_rows(report):
    """Python twin of the page's inflate(): a compacted payload (compact_rows) back to one row per request, in place; returns it."""
    c = report.get('columns') or {}
    if not isinstance(c.get('requests'), list):
        return report
    if len(c['requests']) != c['n']:  # rebuilt row by row (a per-request payload): nothing to inflate
        c.pop('requests', None)
        c.pop('span', None)
        return report
    counts, groups = c['requests'], c['n']
    start, total = [], 0
    for size in counts:
        start.append(total)
        total += size
    rep = lambda a: [a[j] for j in range(groups) for _ in range(counts[j])] if isinstance(a, list) else a
    def split(a):
        if not isinstance(a, list):
            return a
        out = []
        for j in range(groups):
            v, m = a[j], counts[j]
            if v is None:
                out.extend([None] * m)
            else:
                base, rest = divmod(v, m)
                out.extend(base + (1 if k < rest else 0) for k in range(m))
        return out
    rows = lambda a: [k for j in a for k in range(start[j], start[j] + counts[j])] if isinstance(a, list) else a
    ts, prev, ms = [], 0, 0
    for j in range(groups):
        ms += c['ts'][j]
        m, span = counts[j], (c.get('span') or [0] * groups)[j] or 0
        for k in range(m):
            at = ms + (round(span * k / (m - 1)) if m > 1 else 0)
            ts.append(at - prev)
            prev = at
    for k in list(c['idx']):
        c['idx'][k] = rep(c['idx'][k])
    for k in list(c['tokens']):
        c['tokens'][k] = split(c['tokens'][k])
    for k in ('prompt', 'price', 'credit', 'complete', 'interrupted', 'id_synthetic'):
        if k in c:
            c[k] = rep(c[k])
    c['cw1h'], c['ts'], c['id'], c['id_prefix'] = split(c['cw1h']), ts, [None] * total, None
    if isinstance(c.get('environment'), dict) and isinstance(c['environment'].get('rows'), list):
        c['environment']['rows'] = [start[j] for j in c['environment']['rows']]
    usage = report.get('usage')
    if isinstance(usage, dict):
        usage['source_keys'] = rep(usage.get('source_keys'))
        usage['local_rows'] = rows(usage.get('local_rows'))
        for plan in usage.get('plans') or ():
            plan['rows'] = rows(plan['rows'])
        for group in usage.get('groups') or ():
            group['rows'] = rows(group['rows'])
            for turn in group.get('turns') or ():
                turn['rows'] = rows(turn['rows'])
    meta = report.get('analytics_metadata')
    if isinstance(meta, dict):
        idx = (meta.get('request_meta') or {}).get('idx') or {}
        for k in list(idx):
            idx[k] = rep(idx[k])
        for k, v in list((meta.get('efficiency') or {}).items()):
            if isinstance(v, list) and len(v) == groups:
                meta['efficiency'][k] = rep(v)
    c['n'] = total
    c.pop('requests', None)
    c.pop('span', None)
    return report


_ENV_NUMERIC = ('co2e_grams', 'energy_kwh')
_ENV_COMPONENTS = ('operational', 'embodied')


def _finite_nonnegative(value):
    """Return a JSON-safe non-negative number, or None for malformed provider data."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _public_environment(value, redact):
    """Project Berget's provider-reported estimate onto the report's row boundary.

    Numeric accounting fields are retained when valid. Shared reports intentionally
    omit location and methodology strings; private reports may carry those exact
    fields for local provenance. Unknown keys are never copied.
    """
    if not isinstance(value, dict):
        return None
    out = {}
    for key in _ENV_NUMERIC:
        number = _finite_nonnegative(value.get(key))
        if number is not None:
            out[key] = number
    for component in _ENV_COMPONENTS:
        nested = value.get(component)
        if not isinstance(nested, dict):
            continue
        for key in (('co2e_grams', 'energy_kwh') if component == 'operational' else ('co2e_grams',)):
            number = _finite_nonnegative(nested.get(key))
            if number is not None:
                out.setdefault(component, {})[key] = number
    grid = value.get('grid')
    if isinstance(grid, dict):
        carbon = _finite_nonnegative(grid.get('carbon_intensity_gco2e_per_kwh'))
        if carbon is not None:
            out.setdefault('grid', {})['carbon_intensity_gco2e_per_kwh'] = carbon
        if not redact and isinstance(grid.get('region'), str):
            out.setdefault('grid', {})['region'] = grid['region']
    source = value.get('source')
    if source == 'provider_reported_estimate':
        out['source'] = source
    elif not redact and isinstance(source, str) and source:
        out['source'] = source
    if not redact:
        for key in ('methodology', 'methodology_version'):
            if isinstance(value.get(key), str) and value[key]:
                out[key] = value[key]
    return out or None


def build_report(records, source_status, timezone_name='Europe/Stockholm', redact=True, prompt_texts=None, table=None, lang='auto',
                 prompt_context=None, prompt_inputs=None, now=None, credit_table=None, demo=False, limit_hits=None, universe=None, quota=True, all_hits=None, quota_events=None, claude_quota=None, quota_snapshots=None, budgets=None, assigned=None, whole_assigned=None, profile=None, view=None, local_sources=None, include_activity=True, activity_max_turns=120, outcome_items=None):
    """prompt_texts ({(harness, session, turn_id): text or None} from prompt_store) and prompt_context ({key: turn_context dict}) are for
    prompt_inputs ({key: input count or None}) are for private reports only (any of them with redact=True raises);
    credit_table is the ChatGPT credit rate card behind `credit_classes` and the credits fact (None = packaged credits.json); table is the price table behind the `price_classes` unit prices (None = packaged prices). `insights` holds the cost facts (insights.py) for the
    last 30 days before `now` (default: the current time) and for all given records, computed here and never following the page filters; model names
    go through the same redaction as the rows. A private report with texts or contexts also carries `prompt_resume` ({id: {command, codex_link}}, resume.py),
    and demo=True marks it as a fictional demo (the page then explains instead of opening or copying).
    view=None loads the saved display defaults; callers with a custom state directory pass its view explicitly.
    lang=auto (including omission) uses the saved language before browser detection; explicit sv/en wins."""
    from tokenatlas import view as report_view
    view = report_view.for_report(view, redact=redact)
    # Automatic/omitted uses the saved preference; an explicit language wins.
    lang = view['lang'] if lang == 'auto' else lang
    if lang not in LANGS:
        raise ValueError(f'unknown report language {lang!r}; use one of {", ".join(LANGS)}')
    if redact and (prompt_texts is not None or prompt_context is not None or prompt_inputs is not None):
        raise ValueError('prompt text, turn context and input counts cannot be included in a redacted report')
    table = table or pricing.load_prices()
    credit_table = credit_table or credit_rates.packaged()
    zone = ZoneInfo(timezone_name)
    given, given_assigned = records, assigned
    original_records = list(records or ())
    original_assigned = None if assigned is None else {_record_key(record): value for record, value in zip(original_records, assigned)}
    records, annotated_universe, quota_events = _annotate_records(original_records, universe, quota_events or ())
    if universe is not None:
        universe = annotated_universe
    assignment_by_row = original_assigned
    records = sorted(records, key=lambda r: (r['ts'], r['harness'], r['id']))
    if assignment_by_row is not None:assigned = [assignment_by_row[_record_key(r)] for r in records]
    del assignment_by_row
    if isinstance(given, list) and len(given) == len(records) and all(a is b for a, b in zip(records, given)):
        records = given  # the caller's own list, already annotated and in order: results shared with collect's top step stay reusable (TOKEN-189)
        if given_assigned is not None:
            assigned = given_assigned
    is_public_model = public_model_checker(pricing.load_prices(), credit_rates.packaged()) if redact else None  # the packaged tables, never a caller-supplied one: they decide what is public
    aliases = {}
    def alias(kind, value):
        if value in (None, '', 'unknown'):
            return None
        table = aliases.setdefault(kind, {})
        if value not in table:
            table[value] = (f'\x01{CODES[kind]}{len(table) + 1:03d}' if kind in CODES
                            else f'{kind} {len(table) + 1:03d}')
        return table[value]
    named = {}
    for r in records:  # the resolved project's label (projects.py) when the records carry one, else the directory's name
        if r.get('project_id') and r['project_id'] not in named:
            named[r['project_id']] = r.get('project_label') if 'project_path' in r and r.get('project_label') else None
    projects = sorted(named)
    labels = {key: (named[key] or Path(key).name).lstrip('\x01') or PROJECT for key in projects}
    counts, seen = Counter(labels.values()), Counter()
    for key in projects:
        label = labels[key]
        if counts[label] > 1:
            seen[label] += 1
            labels[key] = f'{label} · {seen[label]}'
    def metadata(kind, value, record=None):
        if value is None or not redact:
            return value
        if kind == 'model':
            public = record.get('provider') in PUBLIC_NAMES['provider'] and is_public_model(record.get('provider'), value)
        elif kind == 'plan':
            public = value in _plan_public_names() or value == 'unknown'
        elif record is None:
            public = CONSERVATIVE_NAME.fullmatch(str(value))
        else:
            public = isinstance(value, str) and value in PUBLIC_NAMES[kind]
        return value if public else alias(kind, str(value))
    assigned = prompts.assign_prompts(records) if assigned is None else assigned
    whole_assigned_arg = whole_assigned
    whole, whole_assigned = records, assigned  # the history quota shares are computed over: account-wide counters need every request
    if universe is not None:  # a filtered report: the cards use the whole history's assignment, as the limit hits do
        whole, whole_assigned = universe, whole_assigned_arg if whole_assigned_arg is not None else prompts.assign_prompts(universe)
        full = {prompts.ident(r): a for r, a in zip(universe, whole_assigned)}
        assigned = [full.get(prompts.ident(r), a) for r, a in zip(records, assigned)]
    with progress.step('Build report rows'):
        shown = {}  # prompt key -> ordinal, numbered by first appearance in row order
        rows = []
        for index, record in enumerate(records):
            dt = datetime.fromisoformat(record['ts']).astimezone(zone)
            row = {key: metadata(key, record.get(key), record) for key in
                   ('harness', 'provider', 'model', 'effort', 'thread_kind', 'origin', 'turn_confidence', 'plan')}
            oid = alias('Observation', record.get('id')) if redact else record.get('id')
            row['id'] = None if oid is None else int(oid.rsplit(' ', 1)[1]) if redact else oid
            for key, kind in (('session', 'Session'),
                               ('parent_session', 'Session'), ('turn_id', 'Tur'), ('agent', 'Agent')):
                value = record.get(key)
                if key in ('session', 'parent_session') and value not in (None, '', 'unknown'):
                    value = f"{record['harness']}:{value}"
                row[key] = alias(kind, value) if redact else value
            unit, cw1h = pricing.price_vector(record, table)
            found = assigned[index]
            key = found and tuple(found[:3])  # a tuple, never joined: ids may contain ':' and must not collide
            if key and key not in shown:
                shown[key] = len(shown)
            row.update(prompt=key and shown[key], unit_prices=unit, credit_rates=credit_rates.credit_vector(record, credit_table), cw1h=cw1h, ts=record['ts'], ms=(dt - EPOCH) // timedelta(milliseconds=1),
                       off=int(dt.utcoffset().total_seconds() // 60),
                       project_id=alias('Projekt', record.get('project_id')),
                       project_label=(alias('Projekt', record.get('project_id')) if redact else
                                      labels.get(record.get('project_id'), UNKNOWN_PROJECT)),
                       tokens={key: record['tokens'].get(key) for key in ALL_FIELDS},
                       complete=bool(record['complete']), id_synthetic=bool(record['id_synthetic']),
                       interrupted='interrupted' in (record.get('flags') or ()),
                       warnings=[metadata('Varning', x) for x in record.get('warnings', [])],
                       environment=_public_environment(record.get('environment'), redact)
                       if isinstance(record.get('provider'), str) and record['provider'].casefold() == 'berget' else None)
            rows.append(row)
    turn_outcome = {}
    if outcome_items:  # the outcome badge of a turn card: the worst rating among the threads that ran its requests (ordinal -> outcome; no ids)
        with progress.step('Turn outcomes'):
            turn_outcome = outcomes_mod.turn_outcomes(whole, lambda obs: pricing.price_observation(obs, table), outcome_items,
                                                      [(r, row['prompt']) for r, row in zip(records, rows) if row['prompt'] is not None])
    coverage = {key: source_status.get(key) for key in COVERAGE_FIELDS}
    coverage.update(coverage_complete=False, billing_verified=False)
    coverage['imports'] = [{key: imp.get(key) for key in IMPORT_FIELDS} for imp in source_status.get('imports', [])]
    coverage['remote_sync'] = [] if redact else remote_state.failing(source_status.get('remote_sync'))  # failing hosts (TOKEN-198); host tags stay out of shared reports
    coverage['cloud'] = {k: v for k, v in source_status['cloud'].items() if k != 'incomplete_sessions'} if source_status.get('cloud') else None  # cloud freshness (TOKEN-210) and gaps (TOKEN-212): counts and times, never ids
    coverage['files_by_harness'] = source_status.get('files_by_harness') or {}  # counts only, never paths (#151)
    coverage['ranges'] = []
    for harness in sorted({r['harness'] for r in rows}):
        group = [r for r in rows if r['harness'] == harness]
        coverage['ranges'].append(dict(harness=harness, observations=len(group),
                                       first_event=group[0]['ts'], last_event=group[-1]['ts']))
    now = now or datetime.now(timezone.utc)
    display = lambda provider, model: metadata('model', model, {'provider': provider})
    memo = {'assigned': {id(r): a for r, a in zip(whole, whole_assigned)}}
    cost_of = insights.memo_cost(table, memo)
    plan_facts = subscription_plans.plan_facts(records, table, assigned=assigned)
    if redact:
        for fact in plan_facts.get('plans', []):
            raw = fact.get('plan')
            if raw not in _plan_public_names() and raw != 'unknown':
                safe = alias('plan', raw)
                fact['plan'] = safe
                fact['label'] = safe
    outcome_summaries = {}
    if outcome_items and universe is None:  # a filtered report would show the whole history's ratings
        with progress.step('Cost per outcome'):
            price_of = lambda obs: pricing.price_observation(obs, table)
            for wid, start, end in (('30d', now - timedelta(days=INSIGHT_DAYS), now), ('all', None, None)):
                outcome_summaries[wid] = outcomes_mod.summarize(whole, price_of, outcome_items, start, end)
    # one captured `now` is the exclusive end of the 30-day window: later-dated observations are not 'the last 30 days'
    with progress.step('Quota shares and cost insights'):
        snapshots = shared.call(quota_share.snapshots_from_records, whole, whole_assigned, quota_events or (), claude=claude_quota) if quota else []  # one per window per request that carries a quota
        if quota:
            status_rows = quota_status.collect(whole, quota_events or (), claude=claude_quota, now=now, snapshots=snapshots, extra_snapshots=quota_snapshots)
        else:
            status_rows = None
        shares = quota_share.turn_shares(whole, snapshots, table, cost_of) if snapshots else None
        windows = []
        for wid, start, end in (('30d', now - timedelta(days=INSIGHT_DAYS), now), ('all', None, None)):
            found = insights.cost_facts(records, table, start, end, name=display, memo=memo, credit_table=credit_table, hits=limit_hits, universe=universe, quota=shares)
            next_actions = actions_mod.build(found)  # keys and numbers only: the page renders the texts in its own languages (TOKEN-106)
            windows.append(dict(id=wid, **insights.public(insights.add_outcomes(found, outcome_summaries.get(wid))), actions=next_actions))
    with progress.step('Cache spend'):
        cache_windows = []
        in_scope = {prompts.ident(r) for r in records} if universe is not None else None  # a filtered report counts only its own rows, with the whole history as thread context
        for wid, start, end in (('30d', now - timedelta(days=INSIGHT_DAYS), now), ('all', None, None)):
            found = cache_spend.analyze(whole, table, start, end, top=5, memo=memo, counted=in_scope, keep_ids=True)
            implicit = found.get('implicit_cache')
            found = {k: found[k] for k in ('schema', 'provenance', 'window', 'applicable', 'cache_write_cost_usd', 'total_cost_usd', 'cache_write_share', 'recache_cost_usd', 'causes', 'resume_tax', 'ttl_what_if')}  # prose (assumptions, notes) lives in the page's i18n, not the payload  # no per-model table: model names would need the redaction the cost facts apply
            found['idle_recache_sessions'] = [dict({k: v for k, v in x.items() if k not in ('session', 'session_id')}, session=alias('Session', f"{x['harness']}:{x['session_id']}") if redact else f"{x['harness']}:{x['session_id']}") for x in found.pop('resume_tax')]
            found['ttl_what_if'] = {k: v for k, v in found['ttl_what_if'].items() if k != 'note'}
            if isinstance(implicit, dict):
                found['implicit_cache'] = {
                    'applicable': implicit['applicable'],
                    'total_cost_usd': implicit['total_cost_usd'],
                    'recache_requests': implicit['recache_requests'],
                    'lost_tokens': implicit['lost_tokens'],
                    'penalty_cost_usd': implicit['penalty_cost_usd'],
                    'causes': implicit['causes'],
                    'sessions': [
                        dict(
                            {k: v for k, v in x.items() if k not in ('session', 'session_id', 'project')},
                            session=alias('Session', f"{x['harness']}:{x['session_id']}") if redact else f"{x['harness']}:{x['session_id']}",
                        )
                        for x in implicit.get('sessions') or ()
                    ],
                }
            cache_windows.append(dict(id=wid, **found))
    outcome_windows = []
    for wid, found in outcome_summaries.items():
        keep = ['schema', 'window', 'units', 'unpriced_units', 'rated_cost_usd', 'total_cost_usd', 'coverage', 'total', 'by_harness',
                'malformed_lines', 'units_outside_window', 'units_unresolved', 'threshold', 'min_units', 'shown']
        if not redact:
            keep.append('by_model')  # model names stay out of shared reports
        outcome_windows.append(dict(id=wid, **{k: found[k] for k in keep}))
    if not any(w['units'] for w in outcome_windows):
        outcome_windows = []
    # the page's energy card (filter-following) sums tokens x per-class constant x a multiplier per (provider, model); Claude tiers and models with a published
    # vendor figure have one (the rest is the fallback, multiplier 1), keyed by the provider and model names as the rows carry them (after redaction)
    weights, factor_sources = {}, {}
    for record, row in zip(records, rows):
        mult, src = energy.factor(record.get('provider'), record.get('model'))
        if src != 'fallback':
            weights.setdefault(row['provider'], {})[row['model']] = mult
            factor_sources.setdefault(row['provider'], {})[row['model']] = src
    usage = _usage_payload(records, rows, assigned, shown, prompt_texts, prompt_context, redact, profile, table)
    # Shared reports deliberately omit work context; the client summary uses
    # fixed labels and aggregate row associations only.
    if redact:
        usage['groups'] = []
    request_meta_dict, request_meta_idx = {'speed': [], 'service_tier': []}, {'speed': [], 'service_tier': []}
    request_meta_lookup = {'speed': {}, 'service_tier': {}}
    for record in records:
        tariff = record.get('tariff') if isinstance(record.get('tariff'), dict) else {}
        for field in ('speed', 'service_tier'):
            value = tariff.get(field)
            if not isinstance(value, str) or not value:
                request_meta_idx[field].append(None)
                continue
            if redact and value not in PUBLIC_NAMES[field]:
                value = None
            if value is None:
                request_meta_idx[field].append(None)
                continue
            index = request_meta_lookup[field].get(value)
            if index is None:
                request_meta_dict[field].append(value)
                index = len(request_meta_dict[field]) - 1
                request_meta_lookup[field][value] = index
            request_meta_idx[field].append(index)

    # This is the earliest retained usage observation assigned to a prompt, not necessarily user-input time.
    observed_starts = {}
    observed_start_instants = {}
    for record, found in zip(records, assigned):
        key = tuple(found[:3]) if found else None
        ordinal = shown.get(key) if key else None
        if ordinal is None:
            continue
        instant = datetime.fromisoformat(record['ts'])
        if ordinal not in observed_start_instants or instant < observed_start_instants[ordinal]:
            observed_start_instants[ordinal] = instant
            observed_starts[str(ordinal)] = instant.astimezone(zone).date().isoformat()

    activity_dimensions = ('shell', 'edits', 'web', 'subagents')
    retained_contexts = [
        context for key, context in (prompt_context or {}).items()
        if not redact and context and tuple(key) in shown
    ]
    turns_with_activity = sum(
        1 for context in retained_contexts
        if isinstance(context.get('activity'), dict)
        and any(isinstance(context['activity'].get(field), int)
                and not isinstance(context['activity'].get(field), bool)
                for field in activity_dimensions)
    )
    analytics_metadata = dict(
        request_meta=dict(dict=request_meta_dict, idx=request_meta_idx),
        efficiency=dict(
            auto_review=[r.get('model') == 'codex-auto-review' for r in records],
            rolled_up=[bool(a and a[3] == 'rolled_up') for a in assigned],
        ),
        observed_turn_start_dates=observed_starts,
        activity_coverage=dict(
            source='opt_in_top_k_turn_context', retained_context_turns=len(retained_contexts),
            turns_with_activity=turns_with_activity, dimensions=list(activity_dimensions),
            full_tool_events=False, skills=False,
        ),
    )
    report = dict(version=2, generated_at=now.isoformat(), view=view, capabilities=harnesses.capabilities(resume=False),
                  timezone=timezone_name, lang=lang, privacy='redacted' if redact else 'local',
                  prices_retrieved=table.get('retrieved_on'),
                  columns=encode_columns(rows), coverage=coverage, analytics_metadata=analytics_metadata,
                  energy=dict(per_1k=energy.PER_1K, uncertainty=energy.UNCERTAINTY, tier_multipliers=energy.TIERS, multipliers=weights, factor_sources=factor_sources,
                              vendor_factors=energy.VENDOR_FACTORS, reference_mwh=energy.REFERENCE_MWH,
                              environmental_reference=dict(
                                  water_direct_l_per_kwh=list(energy.WATER_DIRECT_L_PER_KWH),
                                  water_indirect_l_per_kwh=list(energy.WATER_INDIRECT_L_PER_KWH),
                                  co2e_kg_per_kwh=list(energy.CO2E_KG_PER_KWH),
                                  scope='us_grid_only',
                                  sum_water=False,
                              )),
                  insights=dict(days=INSIGHT_DAYS, big_turn=insights.BIG_TURN, windows=windows,
                                plans=plan_facts.get('plans', []), plan_note=plan_facts.get('note')),
                  cache_spend=dict(days=INSIGHT_DAYS, windows=cache_windows),
                  outcomes=dict(days=INSIGHT_DAYS, windows=outcome_windows, turns={str(k): v for k, v in sorted(turn_outcome.items())}) if outcome_windows or turn_outcome else None,
                  usage=usage)
    if quota:
        report['quota_status'] = quota_status.redact(
            status_rows, shared=redact,
            account_alias=lambda value: alias('limit', value),
            plan_alias=lambda value: value if value in _plan_public_names() else alias('plan', value),
        )
        qh_raw = quota_history.build_window_history(
            whole, quota_events or (), table=table, assigned=whole_assigned,
            claude_sidecar=claude_quota, tz=zone, memo=memo, now=now,
        )
        if qh_raw.get('five_hour') or qh_raw.get('weekly'):
            report['quota_history'] = quota_history.redact(
                qh_raw, shared=redact,
                account_alias=lambda value: alias('limit', value),
                plan_alias=lambda value: value if value in _plan_public_names() else alias('plan', value),
                project_alias=lambda value: alias('Projekt', value),
                session_alias=lambda h, s: alias('Session', f'{h}:{s}'),
            )
    if records:
        mt = usage_mod.messages_trend(records, assigned, table, by='day', tz=zone, memo=memo, now=now)
        if mt.get('buckets'):
            if redact:
                def _clean_mt_models(items):
                    out = []
                    for item in items or ():
                        row = dict(item)
                        raw_p, raw_m, raw_h = row.get('provider'), row.get('model'), row.get('harness')
                        row['harness'] = metadata('harness', raw_h, {'harness': raw_h})
                        row['provider'] = metadata('provider', raw_p, {'provider': raw_p})
                        row['model'] = display(raw_p, raw_m)
                        out.append(row)
                    return out
                def _clean_mt_harnesses(items):
                    return [dict(item, harness=metadata('harness', item.get('harness'), {'harness': item.get('harness')})) for item in (items or ())]
                mt = dict(
                    mt,
                    totals=dict(mt['totals'], by_model=_clean_mt_models(mt['totals'].get('by_model')), by_harness=_clean_mt_harnesses(mt['totals'].get('by_harness'))),
                    buckets=[dict(b, by_model=_clean_mt_models(b.get('by_model')), by_harness=_clean_mt_harnesses(b.get('by_harness'))) for b in mt['buckets']],
                )
            report['messages_trend'] = mt
    ag_buckets = usage_mod.antigravity_buckets(whole, table, now=now, quota_events=quota_events or (), memo=memo)
    if ag_buckets:
        report['antigravity_buckets'] = ag_buckets
    if not redact and include_activity and local_sources:
        with progress.step('Tool, skill and LOC activity'):
            act = activity_mod.build_activity(
                records, assigned, table, local=local_sources,
                universe=(whole, whole_assigned) if universe is not None else None,
                by='day', tz=zone, max_turns=activity_max_turns, memo=memo,
            )
            totals_act = act.get('totals') or {}
            if (act.get('coverage') or {}).get('turns_read') or totals_act.get('tool_calls') or totals_act.get('edits'):
                report['activity'] = act
    if prompt_texts is not None:
        report['prompt_texts'] = {shown[tuple(k)]: t for k, t in prompt_texts.items() if t and tuple(k) in shown}
    if prompt_context is not None:
        report['prompt_context'] = {shown[tuple(k)]: c for k, c in prompt_context.items() if c and tuple(k) in shown}
    if prompt_texts is not None or prompt_context is not None:
        found = {}
        for k in {*(prompt_texts or {}), *(prompt_context or {})}:
            info = resume_info(k[0], k[1], ((prompt_context or {}).get(k) or {}).get('cwd')) if tuple(k) in shown else None
            if info:
                found[shown[tuple(k)]] = info
        if found:
            report['prompt_resume'] = found
    def hit_scope(hit):
        # private reports only: the hit's own origin row, in the same encoding as the rows' filter values (so the page can match its filters without the hit's turn)
        scope = hit.get('scope') or {}
        session = scope.get('session')
        return dict(project_id=alias('Projekt', scope.get('project_id')), session=None if session in (None, '', 'unknown') else f"{hit['harness']}:{session}",
                    provider=scope.get('provider'), model=scope.get('model'), effort=scope.get('effort'), agent=scope.get('agent'))
    if limit_hits:
        report['limit_hits'] = [_hit_payload(h, shown, metadata, prompt_texts, redact, zone, None if redact else hit_scope) for h in limit_hits]
    with progress.step('Limit hits and quota windows'):
        if snapshots or getattr(snapshots, 'events', ()):
            report.update(_quota_payload(shares or {}, quota_share.windows(snapshots, last=4, records=whole, cost_of=cost_of, hits=limit_hits if all_hits is None else all_hits), shown, metadata, lambda name: alias('limit', name) if redact else name))  # a limit id is pseudonymized whatever it looks like
    with progress.step('Automatic budgets and calibration'):
        if not redact:  # a shared report has no calibrated share, manual or automatic: with the turn costs it would give the budget (the plan size) away
            auto, _ = shared.call(budget.auto_budgets, whole, all_hits if all_hits is not None else limit_hits, snapshots, table)  # computed here from the history, never stored (#116)
            merged = budget.combine({(b['harness'], b['minutes'], b.get('plan')): b for b in budgets or ()}, auto)
            if merged:
                report.update(_calibration_payload(budget.public(merged), whole, whole_assigned, cost_of, report.get('quota_shares', {}), shown, table))
    if demo:
        report['demo'] = True
    if shown:  # every request of a card's turn, in the whole history: the page labels a share as a whole-turn figure when the selection holds fewer
        sizes = {}
        for found in whole_assigned:
            if found and tuple(found[:3]) in shown:
                sizes[shown[tuple(found[:3])]] = sizes.get(shown[tuple(found[:3])], 0) + 1
        report['prompt_requests'] = sizes
    if prompt_inputs is not None:
        report['prompt_inputs'] = {shown[tuple(k)]: n for k, n in prompt_inputs.items() if isinstance(n, int) and tuple(k) in shown}
    return report


def _quota_payload(shares, windows, shown, metadata, account):
    """Quota shares for the page (quota_share.py): per turn by prompt ordinal, never session or turn ids, and the recent windows of the account.
    `quota_shares` only has turns that are in this report; both keys are left out when there is nothing to show. `account` names a limit id (a
    non-default one such as a model-specific limit; the harness's own default is left out)."""
    found = {}
    for turn, share in quota_share.largest(shares).items():
        if tuple(turn) in shown:
            obs = share['observed']
            low, up = quota_share.bounds(share) or (None, None)
            found[shown[tuple(turn)]] = dict(harness=metadata('harness', share['window_key'][0], {'harness': share['window_key'][0]}), minutes=share['window_key'][2], label=share['label'], percent=quota_share.value(share),
                                             lower=low, upper=up, shared_with=obs and obs['shared_with'])
    out = {}
    if found:
        out['quota_shares'] = found
    windows = sorted(windows, key=lambda w: w['resets_at'])[-MAX_QUOTA_WINDOWS:]  # keeps the table compact when an account has several limits
    if windows:
        out['quota_windows'] = [dict(harness=metadata('harness', w['harness'], w), account=None if w['account'] == w['harness'] else account(w['account']), minutes=w['minutes'], resets_at=w['resets_at'], start=w['start'],
                                     peak_percent=w['peak_percent'], peak_at=w['peak_at'], hit=w['hit'], snapshots=w['snapshots'],
                                     plan=metadata('plan', w.get('plan_type') or 'unknown', {'provider': w['harness']}),
                                     **({'inferred_account': w['inferred_account']} if isinstance(w.get('inferred_account'), int) and not isinstance(w.get('inferred_account'), bool) else {}),
                                     cost=w.get('cost'), unpriced_requests=w.get('unpriced_requests'), uncertain_requests=w.get('uncertain_requests', 0), lower_bound=w.get('lower_bound', False)) for w in windows]
    return out


def _calibration_payload(budgets, whole, assigned, cost_of, found, shown, table):
    """The user's quota calibration (budget.py): `quota_shares` entries labeled 'calibrated' for the cards that have no observed or estimated
    share (list price of the turn over the derived budget, the weekly one first), and `quota_calibration`, the note with the derived budgets.
    Private reports only (build_report): percentages next to turn costs would reveal the plan size."""
    derived = {(b['harness'], b['minutes'], b.get('plan')): b for b in budgets}
    costs = budget.turn_costs(whole, assigned, cost_of, table)  # the whole turn's identified cost, as `top` computes it
    out = {}
    shares = dict(found)
    for key, ordinal in shown.items():
        if ordinal in shares and shares[ordinal]['label'] in ('observed', 'estimate', 'range'):
            continue
        item = budget.share(derived, key[0], *costs[key]) if key in costs else None
        if item:
            shares[ordinal] = dict(harness=key[0], minutes=item['window_minutes'], label=item['label'], percent=item['exact_percent'], shared_with=None,
                                   date=item['calibration']['date'], lower_bound=item['lower_bound'], **({'source': item['calibration']['source'], 'hits': (item['calibration'].get('by_source') or {}).get('limit_hit', 0), 'readings': (item['calibration'].get('by_source') or {}).get('statusline', 0), 'unfit': bool(item.get('unfit'))} if item['label'] == 'auto-calibrated' else {}))
    if shares:
        out['quota_shares'] = shares
    out['quota_calibration'] = [dict(harness=b['harness'], minutes=b['minutes'], plan=b.get('plan'), source=b['source'], budget_usd=round(b['budget_usd'], 2), readings=b['readings'],
                                     spread=b['spread'] and [round(v, 2) for v in b['spread']], date=b['date'],
                                     **({'first_date': b.get('first_date')} if budget.is_auto(b) else {})) for b in budgets]
    return out


def _hit_payload(hit, shown, metadata, texts=None, redact=True, zone=None, scope_of=None):
    """A limit hit for the page: turns are prompt ordinals (as the rows carry them), never session ids or turn ids; ordinal None = not in this report.
    `label` is what names a turn that has no card: its time and agent, plus (private reports only) a stored prompt preview if there is one.
    A shared report names only the allowlisted limit types; any other type is "other". `local_date` is the hit's date in the report's timezone (as the rows' dates are), so the page needs no timezone database of its own. `scope` (private reports only, `scope_of`) is the hit's own origin row metadata as the rows' filter values, for matching the page's project, session, provider, model, effort and agent filters."""
    window = hit.get('window')
    ordinal = lambda turn: shown.get(tuple(turn)) if turn else None
    def label(turn, at):
        if not turn:
            return None
        text = None if redact else (texts or {}).get(tuple(turn))
        return dict(at=at, harness=metadata('harness', turn[0], hit), text=text[:200] if isinstance(text, str) and text else None)
    local = datetime.fromisoformat(hit['at']).astimezone(zone).date().isoformat() if zone else hit['at'][:10]
    payload = dict(harness=metadata('harness', hit['harness'], hit), at=hit['at'], local_date=local, reached=limits.public_reached(hit['reached']) if redact else hit['reached'],
                window_minutes=hit['window_minutes'], resets_at=hit['resets_at'], retries=hit['retries'], prompt=ordinal(hit['turn']),
                label=label(hit['turn'], hit['at']),
                window=window and dict(start=window['start'], end=window['end'], requests=window['requests'], unpriced_requests=window['unpriced_requests'],
                                       cost=window['cost'], lower_bound=window['lower_bound'],
                                       top=[dict(prompt=ordinal(t['turn']), label=label(t['turn'], t['first_ts']), requests=t['requests'], cost=t['cost'], share=t['share'], lower_bound=t['lower_bound'])
                                            for t in window['top']]))
    if scope_of:
        payload['scope'] = scope_of(hit)
    return payload


STATE_META = re.compile(rb'<meta name="tokenatlas-state" content="([0-9a-f]{32})\.([0-9a-f]{32})">')


def read_report_state(path):
    """(identity, data) recorded in an existing regular report file (head only); None when absent, special or unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            found = STATE_META.search(stream.read(4096))
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)
    return tuple(g.decode() for g in found.groups()) if found else None


def pack(value, ascii_only=True):
    payload = json.dumps(value, ensure_ascii=ascii_only, separators=(',', ':'), allow_nan=False)
    return base64.b64encode(gzip.compress(payload.encode('utf-8'), compresslevel=6, mtime=0)).decode('ascii')


def render_report(report, template=None, state=None):
    """The page carries its UI texts (report_i18n.json: {sv, en}) as a second gzip block, apart from the usage data."""
    if template is None:
        template = Path(__file__).with_name('report_template.html').read_text(encoding='utf-8')
    if template.count('__USAGE_DATA__') != 1:
        raise ValueError('report template must contain exactly one data placeholder')
    html = template.replace('__USAGE_DATA__', pack(compact_rows(report)))
    if '__EFFICIENCY_JS__' in html:
        html = html.replace('__EFFICIENCY_JS__', Path(__file__).with_name('efficiency.js').read_text(encoding='utf-8'), 1)
    if '__I18N__' in html:
        html = html.replace('__I18N__', pack(json.loads(Path(__file__).with_name('report_i18n.json').read_text(encoding='utf-8')), ascii_only=False), 1)
    if state is not None:  # right after the charset meta, so it sits within the first bytes of the file
        marker = f'<meta name="tokenatlas-state" content="{state[0]}.{state[1]}">'
        html = html.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + marker, 1)
    return html


def write_report(path, html):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.usage-report-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(html)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != 'nt':
            os.chmod(temporary, 0o600)  # mkstemp already creates 0600; keep it explicit
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
