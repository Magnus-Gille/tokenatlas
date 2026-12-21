"""Fixed context overhead: sizes and floors of what every call re-reads (system prompt, instruction files, skills).

Privacy: only character counts, component/skill names, counts, session ids, timestamps and token counts are
stored, never content.  Instruction-file paths are kept as basename plus a stable hash of the full path.
Tables live in the history database but are owned here; they are rebuilt per session by rescanning (rescan-all
with an upsert per harness+session, no per-file fingerprint), so a rescan of unchanged logs is idempotent.
"""
import hashlib
import json
import re
import sqlite3
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

from tokenatlas import progress

CHARS_PER_TOKEN = 4
from tokenatlas import harnesses
from tokenatlas.harnesses import NAMES as HARNESSES
RESIDUAL_LABEL = 'other: tools, first prompt, unlogged'
COST_LABEL = 'API-equivalent at list price, estimate'
NOTE = ("Relative measures are usage-normalized. Token counts come from each provider's own tokenizer (Claude"
        ' 4.7+ counts about 30% more tokens for the same text), so compare percentages across providers rather than raw tokens.')
_DDL = (
    'CREATE TABLE IF NOT EXISTS overhead_sessions (harness TEXT NOT NULL, session TEXT NOT NULL, is_subagent INTEGER,'
    ' first_ts TEXT, floor_tokens INTEGER, floor_input INTEGER, floor_cache_write INTEGER, floor_cache_read INTEGER,'
    ' calls INTEGER, unidentified_skill_reads INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(harness, session))',
    'CREATE TABLE IF NOT EXISTS overhead_items (harness TEXT NOT NULL, session TEXT NOT NULL, kind TEXT NOT NULL,'
    ' name TEXT NOT NULL, chars INTEGER NOT NULL, source TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS overhead_skill_uses (harness TEXT NOT NULL, session TEXT NOT NULL, name TEXT NOT NULL,'
    ' chars INTEGER NOT NULL, ts TEXT, source TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS overhead_tool_context (harness TEXT NOT NULL, session TEXT NOT NULL, tool TEXT NOT NULL,'
    ' calls INTEGER NOT NULL, chars INTEGER NOT NULL)',
)
_SKILLS = re.compile(r'<skills_instructions>.*?</skills_instructions>', re.S)
_AGENTS = re.compile(r'<INSTRUCTIONS>.*?</INSTRUCTIONS>', re.S)
_ENV = re.compile(r'<environment_context>.*?</environment_context>', re.S)
_AG_USER_RULES = re.compile(r'<user_rules>.*?</user_rules>', re.S)
_AG_SKILLS_BLOCK = re.compile(r'<skills>.*?</skills>', re.S)
_SAFE_TOOL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$')
_SKILL_PATH = re.compile(r'''(?:~|/)[^\s'"`]*?/skills/(?P<name>[A-Za-z0-9][A-Za-z0-9._:-]{0,80})/SKILL\.md''')
_GUTTER = re.compile(r'(?m)^[ \t]*\d+[\t\u2192]')
_FRONT_NAME = re.compile(r'(?m)^name:[ \t]*[\'"]?([A-Za-z0-9][A-Za-z0-9._:-]{0,80})[\'"]?[ \t]*$')
_HEADING = re.compile(r'#{1,6}[ \t]+\S')
_MIN_BODY = 200
_AGENT_FILE = re.compile(r'(?:^|/)agent-([^/]+)\.jsonl$')


def _skill_paths(command):
    """Names of concrete `.../skills/<name>/SKILL.md` paths in a command; [] when any mention is not one.

    A path inside a glob, brace expansion, variable or format pattern (`{ } * $` in its token) is rejected."""
    names = []
    for m in _SKILL_PATH.finditer(command):
        start = max(command.rfind(c, 0, m.start()) for c in ' \t\r\n\'"`') + 1
        ends = [i for i in (command.find(c, m.end()) for c in ' \t\r\n\'"`') if i >= 0]
        token = command[start:min(ends) if ends else len(command)]
        if any(c in token for c in '{}*$'):
            return []
        names.append(m.group('name'))
    return names if names and command.count('SKILL.md') == len(names) else []


def _chunks(output):
    """Text chunks of an exec output without its `Script ... Wall time ... Output:` header.

    A list output is the `text` of its input_text/output_text items; a leading item starting with `Script` and
    holding a `Wall time` line is the header.  A string is one chunk after the first line equal to `Output:`."""
    if isinstance(output, str):
        lines = output.split('\n')
        for i, line in enumerate(lines):
            if line.strip() == 'Output:':
                return ['\n'.join(lines[i + 1:])]
        return [output]
    if not isinstance(output, list):
        return []
    texts = [str(v.get('text') or '') for v in output
             if isinstance(v, dict) and v.get('type') in ('input_text', 'output_text')]
    if texts and texts[0].startswith('Script') and re.search(r'(?m)^Wall time\b', texts[0]):
        texts = texts[1:]
    return texts


def _skill_body(output):
    """(is_body, frontmatter name or None) for a chunk that should be a SKILL.md body."""
    if not isinstance(output, str) or len(output) < _MIN_BODY:
        return False, None
    text = output.lstrip()
    if _GUTTER.match(text):
        text = _GUTTER.sub('', text).lstrip()
    if text.startswith('---'):
        head = text[3:].split('\n---', 1)
        found = _FRONT_NAME.search(head[0]) if len(head) == 2 else None
        return (True, found.group(1)) if found else (False, None)
    return (True, None) if _HEADING.match(text) else (False, None)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _text_len(value):
    """Characters of a string, or of the text parts of a content list; content is measured, never kept."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_text_len(v.get('text') if isinstance(v, dict) else v) for v in value)
    return 0 if value is None else len(json.dumps(value))


def _named(path):
    """Basename plus a stable hash of the full path; the directory itself is never stored."""
    return f'{Path(str(path)).name}#{hashlib.sha256(str(path).encode()).hexdigest()[:10]}'


def _rows(path):
    try:
        handle = open(path, encoding='utf-8', errors='replace')
    except OSError as exc:
        print(f'overhead: cannot read {path.name}: {exc}', file=sys.stderr)
        return
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _session(harness, session, sub=False):
    return {'harness': harness, 'session': session, 'is_subagent': sub, 'first_ts': None, 'floor_tokens': None,
            'floor_breakdown': None, 'calls': 0, 'components': [], 'skill_uses': [], 'tool_context': [],
            'unidentified_skill_reads': 0}


def _floor(row, inp, write, read):
    if row['floor_tokens'] is None and inp + write + read > 0:
        row['floor_tokens'] = inp + write + read
        row['floor_breakdown'] = {'input': inp, 'cache_write': write, 'cache_read': read}


def _item(row, kind, name, chars, source='exact'):
    row['components'].append({'kind': kind, 'name': name, 'chars': chars, 'source': source})


def _dict(value):
    return value if isinstance(value, dict) else {}


def _claude_attachment(row, a):
    kind = a.get('type')
    names = [str(n) for n in a.get('addedNames') or ()]
    if kind == 'skill_listing':
        _item(row, 'skill_listing', f"{_int(a.get('skillCount'))} skills", _text_len(a.get('content')))
    elif kind == 'instructions':
        for f in a.get('files') or ():
            if isinstance(f, dict):
                _item(row, 'instructions', _named(f.get('path')), _text_len(f.get('content')))
    elif kind == 'nested_memory':
        _item(row, 'nested_memory', _named(a.get('path')), _text_len(a.get('content')))
    elif kind == 'mcp_instructions_delta':
        _item(row, 'mcp_instructions', ','.join(names), _text_len(a.get('addedBlocks')))
    elif kind in ('deferred_tools_delta', 'deferred_tools_record'):
        _item(row, 'deferred_tools', ','.join(names), _text_len(a.get('addedLines')))
    elif kind == 'agent_listing_delta':
        _item(row, 'agent_listing', ','.join(str(n) for n in a.get('addedTypes') or ()), _text_len(a.get('addedLines')))
    elif kind == 'prompt_snapshot':
        _item(row, 'system_prompt', 'system_prompt', _text_len(a.get('systemPrompt')))
    elif kind == 'session_context':
        _item(row, 'session_context', 'session_context', _text_len(a.get('context')))


def _scan_claude(root):
    out = []
    for path in sorted(Path(root).rglob('*.jsonl')):
        parts = path.as_posix().replace('\\', '/').split('/')
        sub = 'subagents' in parts
        parent = parts[parts.index('subagents') - 1] if sub else None
        row = _session('claude', f'{parent}/{path.stem}' if sub else path.stem, sub)
        requests, uses, pending = set(), [], {}
        for r in _rows(path):
            row['first_ts'] = row['first_ts'] or r.get('timestamp')
            kind, message = r.get('type'), _dict(r.get('message'))
            if kind == 'attachment':
                _claude_attachment(row, _dict(r.get('attachment')))
            elif kind == 'assistant':
                usage = message.get('usage')
                if isinstance(usage, dict):
                    requests.add(r.get('requestId') or message.get('id') or f'row{len(requests)}')
                    _floor(row, _int(usage.get('input_tokens')), _int(usage.get('cache_creation_input_tokens')),
                           _int(usage.get('cache_read_input_tokens')))
                for block in message.get('content') if isinstance(message.get('content'), list) else ():
                    if isinstance(block, dict) and block.get('type') == 'tool_use' and block.get('name') == 'Skill':
                        pending[block.get('id')] = str(_dict(block.get('input')).get('skill') or 'unknown')
            elif kind == 'user' and r.get('isMeta') and r.get('sourceToolUseID') in pending:
                row['skill_uses'].append({'name': pending.pop(r['sourceToolUseID']), 'chars': _text_len(message.get('content')),
                                          'ts': r.get('timestamp'), 'source': 'exact'})
        row['calls'] = len(requests)
        if row['floor_tokens'] is not None or row['components'] or row['skill_uses']:
            out.append(row)
    return out


def _scan_codex(root):
    out = []
    for path in sorted(Path(root).rglob('rollout-*.jsonl')):
        row = _session('codex', path.stem)
        totals, calls, reads = [], {}, []
        own = None  # the file's own session id: a fork also holds a copy of its parent's session_meta
        for r in _rows(path):
            p = _dict(r.get('payload'))
            row['first_ts'] = row['first_ts'] or p.get('timestamp') or r.get('timestamp')
            kind = r.get('type')
            if kind == 'session_meta':
                if own and p.get('id') and str(p['id']) != own:
                    continue
                own = own or str(p.get('id') or '')
                row['session'] = own or row['session']
                row['is_subagent'] = isinstance(_dict(p.get('source')).get('subagent'), dict)
                _item(row, 'system_prompt', 'system_prompt', _text_len(_dict(p.get('base_instructions')).get('text')))
            elif kind == 'response_item' and p.get('type') == 'message':
                text = '\n'.join(str(_dict(c).get('text') or '') for c in p.get('content') or ())
                if p.get('role') == 'developer':
                    for m in _SKILLS.findall(text):
                        _item(row, 'skills_listing', 'skills_listing', len(m))
                elif p.get('role') == 'user':
                    for pattern, name in ((_AGENTS, 'agents_md'), (_ENV, 'environment_context')):
                        for m in pattern.findall(text):
                            _item(row, name, name, len(m))
            elif kind == 'response_item' and p.get('type') == 'custom_tool_call' and p.get('name') == 'exec':
                command = str(p.get('input') or '')
                if 'SKILL.md' in command:
                    calls[p.get('call_id')] = (_skill_paths(command), r.get('timestamp'))
            elif kind == 'response_item' and p.get('type') == 'custom_tool_call_output' and p.get('call_id') in calls:
                names, ts = calls.pop(p['call_id'])
                good = [(len(c), _skill_body(c)[1]) for c in _chunks(p.get('output')) if _skill_body(c)[0]]
                if not names or not good:
                    row['unidentified_skill_reads'] += 1
                    continue
                if len(names) == 1:
                    size, declared = next((g for g in good if g[1] == names[0]), good[0])
                    sized = [(declared or names[0], size)]
                else:  # several concrete paths: match chunks by frontmatter name, else split equally
                    by_name = {}
                    for size, declared in good:
                        by_name.setdefault(declared, size)
                    if all(n in by_name for n in names):
                        sized = [(n, by_name[n]) for n in names]
                    else:
                        sized = [(n, sum(g[0] for g in good) // len(names)) for n in names]
                for name, size in sized:
                    row['skill_uses'].append({'name': name, 'chars': size, 'ts': ts, 'source': 'heuristic'})
            elif kind == 'event_msg' and p.get('type') == 'token_count' and isinstance(p.get('info'), dict):
                info = p['info']
                last = _dict(info.get('last_token_usage'))
                total = _dict(info.get('total_token_usage')).get('total_tokens')
                if last and (total is None or total not in totals):
                    totals.append(total)
                    total_in, cached = _int(last.get('input_tokens')), _int(last.get('cached_input_tokens'))
                    if row['floor_tokens'] is None:
                        _floor(row, total_in - min(cached, total_in), 0, min(cached, total_in))
        row['calls'] = len(totals)
        if row['floor_tokens'] is not None or row['components'] or row['skill_uses'] or row['unidentified_skill_reads']:
            out.append(row)
    return out


def _scan_pi(root):
    out = []
    for path in sorted(Path(root).rglob('*.jsonl')):
        row, seen = _session('pi', path.stem), set()
        for r in _rows(path):
            if r.get('type') == 'session':
                row['session'] = str(r.get('id') or row['session'])
                row['first_ts'] = r.get('timestamp')
            usage = _dict(_dict(r.get('message')).get('usage'))
            if r.get('type') == 'message' and _dict(r.get('message')).get('role') == 'assistant' and usage:
                inp, write, read = _int(usage.get('input')), _int(usage.get('cacheWrite')), _int(usage.get('cacheRead'))
                if inp + write + read > 0:
                    row['first_ts'] = row['first_ts'] or r.get('timestamp')
                    seen.add(_dict(r.get('message')).get('responseId') or r.get('id') or f'row{len(seen)}')
                    _floor(row, inp, write, read)
        row['calls'] = len(seen)
        if row['floor_tokens'] is not None:
            out.append(row)
    return out


def _ms(value):
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f'{int(value) % 1000:03d}Z'
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def _scan_opencode(root):
    try:
        con = sqlite3.connect(Path(root).expanduser().resolve().as_uri() + '?mode=ro', uri=True)
    except sqlite3.Error as exc:
        print(f'overhead: cannot open opencode database: {exc}', file=sys.stderr)
        return []
    rows = {}
    try:
        con.execute('PRAGMA query_only=ON')
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        parents = dict(con.execute('SELECT id, parent_id FROM session')) if 'session' in tables else {}
        for sid, created, data in con.execute('SELECT session_id, time_created, data FROM message ORDER BY time_created, id'):
            try:
                d = json.loads(data)
            except (TypeError, ValueError):
                continue
            row = rows.setdefault(sid, _session('opencode', sid, parents.get(sid) is not None))
            row['first_ts'] = row['first_ts'] or _ms(created)
            tokens = _dict(_dict(d).get('tokens'))
            if _dict(d).get('role') == 'assistant' and tokens:
                cache = _dict(tokens.get('cache'))
                inp, read, write = _int(tokens.get('input')), _int(cache.get('read')), _int(cache.get('write'))
                if inp + read + write > 0:
                    row['calls'] += 1
                    _floor(row, inp, write, read)
        if 'part' in tables:
            for sid, created, data in con.execute('SELECT session_id, time_created, data FROM part ORDER BY time_created, id'):
                try:
                    d = json.loads(data)
                except (TypeError, ValueError):
                    continue
                if _dict(d).get('type') == 'tool' and d.get('tool') == 'skill':
                    state = _dict(d.get('state'))
                    row = rows.setdefault(sid, _session('opencode', sid, parents.get(sid) is not None))
                    row['skill_uses'].append({'name': str(_dict(state.get('input')).get('name') or 'unknown'),
                                              'chars': _text_len(state.get('output')), 'ts': _ms(created), 'source': 'exact'})
    finally:
        con.close()
    return [r for r in rows.values() if r['floor_tokens'] is not None or r['skill_uses']]


def _unquote_ag_arg(value):
    if not isinstance(value, str):
        return None
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return value


def _antigravity_preferred_transcript(path_or_logs, cid=None):
    """Prefer sibling `transcript_full.jsonl` over truncated `transcript.jsonl`."""
    p = Path(path_or_logs)
    if cid is not None:
        logs_dir = p / 'brain' / cid / '.system_generated' / 'logs'
        for name in ('transcript_full.jsonl', 'transcript.jsonl'):
            cand = logs_dir / name
            if cand.is_file():
                return cand
        return None
    if p.name == 'transcript.jsonl':
        full = p.with_name('transcript_full.jsonl')
        if full.is_file():
            return full
    return p if p.is_file() else None


def _antigravity_static_items(cwd, app_dir, cache):
    """Privacy-safe static instruction-file sizes for an Antigravity workspace/global root (names hashed, never content)."""
    key = (cwd or '', str(app_dir))
    if key in cache:
        return cache[key]
    candidates = []
    if isinstance(cwd, str) and cwd:
        try:
            cwd_path = Path(cwd)
            if cwd_path.is_dir():
                for rel in ('GEMINI.md', 'AGENTS.md', 'CLAUDE.md', Path('.gemini') / 'GEMINI.md'):
                    candidates.append(cwd_path / rel)
        except OSError:
            pass
    try:
        candidates.append(Path(app_dir).parent / 'GEMINI.md')
    except OSError:
        pass
    items, seen = [], set()
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            resolved = str(cand.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            chars = cand.stat().st_size
        except OSError:
            continue
        if chars > 0:
            items.append({'kind': 'instructions', 'name': _named(resolved), 'chars': chars, 'source': 'estimated'})
    cache[key] = items
    return items


def _scan_antigravity_transcript(tf, cid):
    """Scan an Antigravity transcript (`transcript_full.jsonl` preferred) for skill reads, per-tool context size, and embedded rules/skills."""
    trows = list(_rows(tf))
    by_step = {r['step_index']: r for r in trows if isinstance(r.get('step_index'), int)}
    by_call_id = {}
    for r in trows:
        if r.get('type') not in ('PLANNER_RESPONSE', 'USER_INPUT'):
            cid_key = r.get('tool_call_id') or r.get('call_id')
            if isinstance(cid_key, str) and cid_key:
                by_call_id[cid_key] = r
    first_ts, parent_cid, uses, embedded = None, None, [], []
    tool_totals = {}
    seen_embedded = set()
    for pos, r in enumerate(trows):
        ts = r.get('created_at') or r.get('timestamp')
        if ts and first_ts is None:
            first_ts = ts
        if parent_cid is None:
            parent = r.get('parent_conversation_id') or r.get('parent_session_id')
            if isinstance(parent, str) and parent and parent != cid:
                parent_cid = parent
        content = r.get('content')
        if isinstance(content, str) and r.get('type') in ('SYSTEM_MESSAGE', 'USER_INPUT'):
            for kind, pat in (('user_rules', _AG_USER_RULES), ('skills_listing', _AG_SKILLS_BLOCK)):
                if kind not in seen_embedded:
                    m = pat.search(content)
                    if m:
                        seen_embedded.add(kind)
                        embedded.append({'kind': kind, 'name': kind, 'chars': len(m.group(0)), 'source': 'exact'})
        tool_calls = r.get('tool_calls')
        if not isinstance(tool_calls, list):
            continue
        sidx = r.get('step_index')
        for j, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            tool_name = tc.get('name')
            res = None
            tc_id = tc.get('id') or tc.get('call_id') or tc.get('tool_call_id')
            if isinstance(tc_id, str) and tc_id in by_call_id:
                res = by_call_id[tc_id]
            elif isinstance(sidx, int):
                cand = by_step.get(sidx + 1 + j)
                if cand is not None and cand.get('type') not in ('PLANNER_RESPONSE', 'USER_INPUT'):
                    res = cand
            elif pos + 1 + j < len(trows):
                cand = trows[pos + 1 + j]
                if cand.get('type') not in ('PLANNER_RESPONSE', 'USER_INPUT'):
                    res = cand
            chars = _text_len(res.get('content') if res.get('content') is not None else res.get('output')) if res is not None else 0
            if isinstance(tool_name, str) and _SAFE_TOOL.match(tool_name):
                entry = tool_totals.setdefault(tool_name, {'calls': 0, 'chars': 0})
                entry['calls'] += 1
                entry['chars'] += chars
            if tool_name not in ('read_file', 'view_file'):
                continue
            args = _dict(tc.get('args') or tc.get('arguments') or tc.get('input'))
            raw_path = _unquote_ag_arg(
                args.get('Path') or args.get('AbsolutePath') or args.get('path')
                or args.get('absolute_path') or args.get('file_path'))
            if not raw_path:
                continue
            m = _SKILL_PATH.search(raw_path)
            if not m:
                continue
            uses.append({'name': m.group('name'), 'chars': chars, 'ts': ts, 'source': 'exact'})
    tool_context = [{'tool': name, 'calls': v['calls'], 'chars': v['chars']}
                    for name, v in sorted(tool_totals.items(), key=lambda kv: (-kv[1]['chars'], kv[0]))]
    return uses, tool_context, embedded, first_ts, bool(parent_cid)


def _scan_antigravity(root):
    from tokenatlas import why
    root_path = Path(root)
    sources = why.antigravity_sources(root_path)
    if not sources:
        return []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    far_future = datetime(9999, 1, 1, tzinfo=timezone.utc)
    records = why.collect_antigravity(root_path, epoch, far_future, paths=sources)
    by_sid = {}
    for rec in records:
        by_sid.setdefault(rec.session_id, []).append(rec)

    rows, session_cwd, session_app_dir = {}, {}, {}
    for sid, s_recs in by_sid.items():
        sub = any(bool(rec.parent_session_id) for rec in s_recs)
        row = rows.setdefault(sid, _session('antigravity', sid, sub))
        # Prefer primary model calls over auxiliary checkpoint steps for floor & call counts.
        primary = [rec for rec in s_recs if rec.model != 'antigravity-checkpoint'
                   and _int(rec.fresh_input) + _int(rec.cache_write) + _int(rec.cache_read) > 0]
        floor_recs = primary or [rec for rec in s_recs
                                 if _int(rec.fresh_input) + _int(rec.cache_write) + _int(rec.cache_read) > 0]
        for rec in s_recs:
            if rec.cwd and sid not in session_cwd:
                session_cwd[sid] = rec.cwd
            ts_dt = rec.session_started_at or rec.timestamp
            if ts_dt is not None:
                ts_str = ts_dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
                if row['first_ts'] is None or _moment(ts_str) < _moment(row['first_ts']):
                    row['first_ts'] = ts_str
        for rec in floor_recs:
            inp, write, read = _int(rec.fresh_input), _int(rec.cache_write), _int(rec.cache_read)
            row['calls'] += 1
            _floor(row, inp, write, read)

    transcripts, app_dirs = {}, set()
    for path in sources:
        app_dir = why._antigravity_app_dir(path)
        app_dirs.add(app_dir)
        if path.name in ('transcript.jsonl', 'transcript_full.jsonl'):
            cid = (path.parent.parent.parent.name
                   if path.parent.name == 'logs' and path.parent.parent.name == '.system_generated'
                   else path.parent.name)
            session_app_dir.setdefault(cid, app_dir)
            tf = _antigravity_preferred_transcript(path)
            if tf is not None:
                transcripts.setdefault(cid, tf)
        elif path.suffix == '.db':
            cid = path.stem
            if cid not in rows:
                try:
                    with why._open_sqlite_readonly(path) as con:
                        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        if 'trajectory_meta' in tables:
                            meta_row = con.execute('SELECT cascade_id FROM trajectory_meta LIMIT 1').fetchone()
                            if meta_row and isinstance(meta_row[0], str) and meta_row[0]:
                                cid = meta_row[0]
                except (sqlite3.Error, OSError):
                    pass
            session_app_dir.setdefault(cid, app_dir)
            for cand_cid in dict.fromkeys((path.stem, cid)):
                tf = _antigravity_preferred_transcript(app_dir, cand_cid)
                if tf is not None:
                    transcripts.setdefault(cid, tf)
                    break
    for sid in rows:
        if sid not in transcripts:
            for app_dir in sorted(app_dirs):
                tf = _antigravity_preferred_transcript(app_dir, sid)
                if tf is not None:
                    transcripts[sid] = tf
                    session_app_dir.setdefault(sid, app_dir)
                    break

    for cid, tf in sorted(transcripts.items()):
        uses, tool_ctx, embedded, first_ts, is_sub = _scan_antigravity_transcript(tf, cid)
        if uses or tool_ctx or embedded:
            row = rows.setdefault(cid, _session('antigravity', cid, is_sub))
            if row['first_ts'] is None and first_ts:
                row['first_ts'] = first_ts
            row['skill_uses'].extend(uses)
            row['tool_context'].extend(tool_ctx)
            row['components'].extend(embedded)

    static_cache = {}
    default_app_dir = sorted(app_dirs)[0] if app_dirs else root_path
    for sid, row in rows.items():
        if row['floor_tokens'] is not None or row['skill_uses']:
            static_items = _antigravity_static_items(session_cwd.get(sid), session_app_dir.get(sid, default_app_dir), static_cache)
            if static_items:
                row['components'].extend(dict(item) for item in static_items)

    return [r for _, r in sorted(rows.items()) if r['floor_tokens'] is not None or r['skill_uses']]


def scan(harness, root):
    """Session dicts for one harness root.  `calls` counts distinct priced requests (Claude requestId, else
    message id; Codex distinct cumulative totals; Pi responseId/entry id; OpenCode assistant messages with tokens;
    Antigravity model calls with tokens)."""
    return {'claude': _scan_claude, 'codex': _scan_codex, 'pi': _scan_pi, 'opencode': _scan_opencode,
            'antigravity': _scan_antigravity, 'gemini': lambda _root: []}[harness](root)


def ensure(db):
    for sql in _DDL:
        db.execute(sql)
    if 'unidentified_skill_reads' not in {r[1] for r in db.execute('PRAGMA table_info(overhead_sessions)')}:
        db.execute('ALTER TABLE overhead_sessions ADD COLUMN unidentified_skill_reads INTEGER NOT NULL DEFAULT 0')


def save(db, harness, sessions):
    """Upsert sessions by harness+session; a session's items and skill uses are replaced wholesale."""
    if not db.in_transaction:
        db.execute('BEGIN')
    ensure(db)
    for s in sessions:
        key = (harness, s['session'])
        b = s['floor_breakdown'] or {}
        for table in ('overhead_items', 'overhead_skill_uses', 'overhead_tool_context'):
            db.execute(f'DELETE FROM {table} WHERE harness=? AND session=?', key)
        db.execute('INSERT OR REPLACE INTO overhead_sessions VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (*key, int(s['is_subagent']), s['first_ts'], s['floor_tokens'], b.get('input'), b.get('cache_write'),
                    b.get('cache_read'), s['calls'], s.get('unidentified_skill_reads', 0)))
        db.executemany('INSERT INTO overhead_items VALUES (?,?,?,?,?,?)',
                       [(*key, c['kind'], c['name'], c['chars'], c['source']) for c in s['components']])
        db.executemany('INSERT INTO overhead_skill_uses VALUES (?,?,?,?,?,?)',
                       [(*key, u['name'], u['chars'], u['ts'], u['source']) for u in s['skill_uses']])
        db.executemany('INSERT INTO overhead_tool_context VALUES (?,?,?,?,?)',
                       [(*key, t['tool'], t['calls'], t['chars']) for t in s.get('tool_context') or ()])
    db.commit()


def _pct(values, q):
    values = sorted(values)
    pos = (len(values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def _moment(text):
    if not text:
        return None
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _slashed(path):
    """Imported snapshots may carry Windows source paths; match both separators."""
    return path.replace('\\', '/')


def _dominant_tariff(records, models):
    """Per (harness, session key): (most common tariff among the dominant model's records, whether tariffs differ)."""
    seen = {}
    for r in records:
        key = (r.get('harness'), str(r.get('session')).split('/')[0])
        if models.get(key) == (r.get('provider'), r.get('model')):
            label = json.dumps(r.get('tariff'), sort_keys=True)
            seen.setdefault(key, {}).setdefault(label, [0, r.get('tariff')])[0] += 1
    best = {k: max(sorted(v), key=lambda label: v[label][0]) for k, v in seen.items()}
    return {k: (v[best[k]][1], len(v) > 1) for k, v in seen.items()}


def _add_cost(total, cost, currency):
    """Add one priced amount to a {currency: amount} map; None (any unpriced part) stays None."""
    if total is None or cost is None:
        return None
    total[currency or '?'] = total.get(currency or '?', 0.0) + cost
    return total


def _is_aux_unpriced(record, priced=None):
    """True only for Antigravity CLI step_type=23 auxiliary checkpoints (never other explicit-unpriced models)."""
    return record.get('model') == 'antigravity-checkpoint'


def _dominant(records, table=None):
    """Per (harness, session key): dominant (provider, model), skipping `antigravity-checkpoint` when real models exist."""
    all_counts, primary_counts = {}, {}
    for r in records:
        key = (r.get('harness'), str(r.get('session')).split('/')[0])
        pm = (r.get('provider'), r.get('model'))
        am = all_counts.setdefault(key, {})
        am[pm] = am.get(pm, 0) + 1
        if pm[1] != 'antigravity-checkpoint':
            pm_map = primary_counts.setdefault(key, {})
            pm_map[pm] = pm_map.get(pm, 0) + 1
    out = {}
    for k, v in all_counts.items():
        pool = primary_counts.get(k) or v
        out[k] = max(sorted(pool, key=str), key=pool.get)
    return out


def _joined(records, table):
    """Per (harness, session key) history totals: input, output, cost (None when any non-auxiliary observation lacks it),
    whether output is a lower bound.  Claude subagent rows are keyed by session and agent file id (else agent field) apart from the main rows."""
    from tokenatlas import pricing
    out = {}
    for r in records:
        sub = r.get('harness') == 'claude' and r.get('thread_kind') == 'subagent'
        if sub:  # the transcript file name carries the agent id; the agent field is a type, kept as a fallback
            found = next((m.group(1) for m in map(_AGENT_FILE.search, map(_slashed, r.get('sources') or ())) if m), None)
            key = (r.get('harness'), (str(r.get('session')), 'file', found) if found
                   else (str(r.get('session')), 'agent', str(r.get('agent'))))
        else:
            key = (r.get('harness'), str(r.get('session')))
        t = r.get('tokens') or {}
        cls = [t.get(k) for k in ('fresh_input', 'cache_write', 'cache_read')]
        e = out.setdefault(key, {'input': 0, 'output': 0, 'cost': {}, 'lower': False, '_priced': 0})
        e['input'] = None if e['input'] is None or None in cls else e['input'] + sum(cls)
        e['output'] = None if e['output'] is None or t.get('output') is None else e['output'] + t['output']
        priced = pricing.price_observation(r, table) if table is not None else {'cost': None}
        if priced['cost'] is not None:
            e['_priced'] += 1
            e['cost'] = _add_cost(e['cost'], priced['cost'], priced.get('currency'))
        elif not _is_aux_unpriced(r, priced):
            e['cost'] = None
        e['lower'] = e['lower'] or 'output_not_final' in (r.get('warnings') or ())
    for e in out.values():
        if e.pop('_priced', 0) == 0:
            e['cost'] = None
    return out


def _lookup(joined, h, s, sub):
    """History totals for an overhead session; (totals, reason for exclusion)."""
    if h == 'claude' and sub:
        parent, _, stem = s.partition('/')
        ident = stem[6:] if stem.startswith('agent-') else stem
        for key in ((parent, 'file', ident), (parent, 'agent', stem), (parent, 'agent', ident)):
            if (h, key) in joined:
                return joined[(h, key)], None
        return None, 'subagent_unmatched'
    found = joined.get((h, s.split('/')[0] if h == 'claude' else s))
    return found, None if found else 'no_history_records'


def _share(num, den, scale=100):
    return num / den * scale if den else None


def _cost_shares(pairs, scale=100):
    """Fixed share of cost per currency over (recurring map, total map) pairs; only currencies with a total."""
    currencies = sorted({c for _, total in pairs for c in total})
    shares = {c: _share(sum(f.get(c, 0.0) for f, _ in pairs), sum(t.get(c, 0.0) for _, t in pairs), scale) for c in currencies}
    return {c: v for c, v in shares.items() if v is not None}


def _relative(h, mine, joined, rec_costs):
    """Usage-normalized measures for one harness; each metric reports its own n and the exclusions by reason."""
    ex = {'input': {}, 'output': {}, 'cost': {}}
    used = {'input': [], 'output': [], 'cost': []}
    lower = False
    subs = {'sessions': 0, 'matched': 0, 'excluded': 0}

    def skip(kinds, reason):
        for k in kinds:
            ex[k][reason] = ex[k].get(reason, 0) + 1
    for s, v in mine.items():
        subs['sessions'] += h == 'claude' and v['sub']
        if v['floor'] is None:
            skip(ex, 'no_floor')
            continue
        e, reason = _lookup(joined, h, s, v['sub'])
        if h == 'claude' and v['sub']:
            subs['matched' if e else 'excluded'] += 1
        if e is None:
            skip(ex, reason)
            continue
        fixed = v['floor'] * v['calls'] if e['input'] is None else min(v['floor'] * v['calls'], e['input'])
        if e['input'] is None:
            skip(('input', 'cost'), 'tokens_unknown')
        else:
            used['input'].append((fixed, e['input']))
        if e['output'] is None:
            skip(('output',), 'tokens_unknown')
        else:
            used['output'].append((fixed, e['output']))
            lower = lower or e['lower']
        if e['input'] is not None:
            if e['cost'] is None or rec_costs.get(s) is None:
                skip(('cost',), 'cost_unknown')
            else:
                used['cost'].append((rec_costs[s], e['cost']))
    inp, out, cost = used['input'], used['output'], used['cost']
    calls = [v['calls'] for v in mine.values() if v['floor'] is not None]
    floors = [v['floor'] for v in mine.values() if v['floor'] is not None]
    return {
        'floor_per_call': {'median': statistics.median(floors) if floors else None,
                           'p10': _pct(floors, 0.1) if floors else None, 'p90': _pct(floors, 0.9) if floors else None,
                           'n': len(floors)},
        'fixed_share_of_input': {'pct': _share(sum(f for f, _ in inp), sum(i for _, i in inp)),
                                 'share': _share(sum(f for f, _ in inp), sum(i for _, i in inp), 1),
                                 'median_session_share': statistics.median(f / i for f, i in inp if i) if any(i for _, i in inp) else None,
                                 'median_session_pct': statistics.median(f / i * 100 for f, i in inp if i) if any(i for _, i in inp) else None,
                                 'n': len(inp)},
        'fixed_per_1k_output': {'value': _share(sum(f for f, _ in out), sum(o for _, o in out), 1000),
                                'output_lower_bound': lower, 'n': len(out)},
        'fixed_cost_share': {'pct': _cost_shares(cost), 'share': _cost_shares(cost, 1), 'n': len(cost)},
        'calls_per_session': {'median': statistics.median(calls) if calls else None,
                              'p90': _pct(calls, 0.9) if calls else None, 'n': len(calls)},
        'excluded': ex, 'subagents': subs}


def summarize(db, since=None, until=None, harness=None, records=None, prices=None):
    """Per-harness floor distribution, estimated component tokens, residual, skill uses and recurring cost.

    `records` (History.records) supplies each session's dominant model; without it the cost stays None.  It may be a
    callable taking `sessions=` (the (harness, history session) pairs selected here), invoked only when the selection
    is non-empty, so only those sessions are loaded: loading the full history is slow (TOKEN-196).
    """
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'overhead_sessions', 'overhead_items', 'overhead_skill_uses'} <= tables:
        return {'chars_per_token': CHARS_PER_TOKEN, 'token_basis': 'estimate', 'harnesses': {},
                'reason': 'No overhead tables are stored in this history database. Run `tokenatlas overhead --refresh` to collect overhead metadata.'}
    lo, hi = _moment(since), _moment(until)
    sessions = {}
    overhead_columns = {row[1] for row in db.execute('PRAGMA table_info(overhead_sessions)')}
    unidentified_expr = 'unidentified_skill_reads' if 'unidentified_skill_reads' in overhead_columns else '0'
    for h, s, sub, ts, floor, inp, write, read, calls, unidentified in db.execute(
            'SELECT harness, session, is_subagent, first_ts, floor_tokens, floor_input, floor_cache_write,'
            f' floor_cache_read, calls, {unidentified_expr} FROM overhead_sessions ORDER BY harness, session'):
        when = _moment(ts)
        if harness not in (None, h) or (lo and (when is None or when < lo)) or (hi and (when is None or when >= hi)):
            continue
        sessions[(h, s)] = {'floor': floor, 'calls': calls, 'kinds': {}, 'skills': [], 'tools': {}, 'sub': bool(sub),
                          'unidentified': unidentified}
    for h, s, kind, chars in db.execute('SELECT harness, session, kind, chars FROM overhead_items'):
        if (h, s) in sessions:
            sessions[(h, s)]['kinds'][kind] = sessions[(h, s)]['kinds'].get(kind, 0) + chars
    for h, s, name, chars, source in db.execute('SELECT harness, session, name, chars, source FROM overhead_skill_uses'):
        if (h, s) in sessions:
            sessions[(h, s)]['skills'].append((name, chars, source))
    if 'overhead_tool_context' in tables:
        for h, s, tool, calls_n, chars in db.execute('SELECT harness, session, tool, calls, chars FROM overhead_tool_context'):
            if (h, s) in sessions:
                cur = sessions[(h, s)]['tools'].setdefault(tool, [0, 0])
                cur[0] += calls_n
                cur[1] += chars
    table, tariffs = None, {}
    if callable(records):
        # History keys a Claude subagent by its parent session; the full overhead key is kept too, for any other harness.
        wanted = {(h, key) for h, s in sessions for key in (s, s.split('/')[0])}
        records = records(sessions=wanted) if sessions else None
    if records is not None:
        from tokenatlas import pricing
        table = prices if prices is not None else pricing.load_prices()
        models, joined = _dominant(records, table), _joined(records, table)
        tariffs = _dominant_tariff(records, models)
    joined = joined if records is not None else {}
    result = {'chars_per_token': CHARS_PER_TOKEN, 'token_basis': 'estimate', 'harnesses': {}}
    for h in sorted({k[0] for k in sessions}):
        mine = {k[1]: v for k, v in sessions.items() if k[0] == h}
        floors = [v['floor'] for v in mine.values() if v['floor'] is not None]
        kinds, skills, tools, residual = {}, {}, {}, []
        for v in mine.values():
            for kind, chars in v['kinds'].items():
                kinds.setdefault(kind, []).append(chars)
            for name, chars, source in v['skills']:
                skills.setdefault((name, source), []).append(chars)
            for tool, (t_calls, t_chars) in v['tools'].items():
                agg = tools.setdefault(tool, [0, 0, 0])
                agg[0] += t_calls
                agg[1] += t_chars
                agg[2] += 1
            if v['kinds'] and v['floor'] is not None:
                residual.append(v['floor'] - sum(v['kinds'].values()) / CHARS_PER_TOKEN)
        cost, priced, unpriced, rec_costs, assumptions = {}, 0, 0, {}, set()
        for s, v in mine.items():
            if v['floor'] is None:
                continue
            price, currency = None, None
            key = (h, s.split('/')[0])
            model = models.get(key) if table is not None else None
            tariff, mixed = tariffs.get(key, (None, False))
            if model and v['calls'] > 1:
                one = pricing.price_observation({'harness': h, 'provider': model[0], 'model': model[1], 'tariff': tariff,
                                                 'tokens': {'fresh_input': 0, 'cache_read': v['floor'], 'cache_write': 0,
                                                            'output': 0}}, table)
                price, currency = one['cost'], one['currency']
            elif model and v['calls'] <= 1:
                price = 0.0
            if price is None:
                unpriced += 1
            else:
                amount = price * max(v['calls'] - 1, 0)
                rec_costs[s] = {}
                if currency:  # a one-call session re-reads nothing and has no currency; it adds to no map
                    rec_costs[s] = {currency: amount}
                    _add_cost(cost, amount, currency)
                if mixed:
                    assumptions.add('mixed tariffs in session')
                priced += 1
        result['harnesses'][h] = {
            'sessions': len(mine), 'subagent_sessions': sum(v['sub'] for v in mine.values()),
            'floor': {'n': len(floors), 'median': statistics.median(floors) if floors else None,
                      'p10': _pct(floors, 0.1) if floors else None, 'p90': _pct(floors, 0.9) if floors else None},
            'components_supported': bool(harnesses.HARNESSES[h]['overhead_components']),  # False: this harness records no components at all
            'components_available': bool(kinds) if harnesses.HARNESSES[h]['overhead_components'] else None,  # None = not supported; False = supported, none found
            'components': {k: {'n': len(c), 'median_chars': statistics.median(c),
                               'estimated_tokens': statistics.median(c) / CHARS_PER_TOKEN, 'label': 'estimate'}
                           for k, c in sorted(kinds.items())},
            'residual': {'median_tokens': statistics.median(residual) if residual else None, 'label': RESIDUAL_LABEL},
            'unidentified_skill_reads': sum(v['unidentified'] for v in mine.values()),
            'skill_uses': [{'name': n, 'source': src, 'count': len(c), 'median_chars': statistics.median(c),
                            'estimated_tokens': statistics.median(c) / CHARS_PER_TOKEN, 'label': 'estimate'}
                           for (n, src), c in sorted(skills.items(), key=lambda i: (-len(i[1]), i[0]))],
            'tool_context': [{'tool': tool, 'calls': agg[0], 'total_chars': agg[1],
                              'estimated_tokens': agg[1] / CHARS_PER_TOKEN, 'sessions': agg[2], 'label': 'estimate'}
                             for tool, agg in sorted(tools.items(), key=lambda i: (-i[1][1], i[0]))],
            'relative': _relative(h, mine, joined, rec_costs),
            'recurring_cost': {'cost': cost if priced else None, 'assumptions': sorted(assumptions), 'sessions_priced': priced,
                               'sessions_unpriced': unpriced, 'label': COST_LABEL}}
    return result


def _n(value):
    return '-' if value is None else f'{value:,.0f}'


def _p(value):
    return '-' if value is None else f'{value:.1f}%'


def _by_currency(values, fmt):
    """`USD 12.34, EUR 1.20` for a {currency: value} map; '-' when empty."""
    return ', '.join(f'{c} {fmt(v)}' for c, v in sorted(values.items())) if values else '-'


def render(result):
    lines = [NOTE, '']
    if result.get('reason') and not result['harnesses']:
        lines += [result['reason'], '']
    rows = sorted(((h, r['relative']) for h, r in result['harnesses'].items()),
                  key=lambda i: (i[1]['fixed_share_of_input']['pct'] is None, i[1]['fixed_share_of_input']['pct'] or 0, i[0]))
    if rows:
        cols = ('harness', 'floor/call', 'fixed % of input', 'fixed per 1k output', 'fixed % of cost', 'calls/session', 'n')
        lines.append('floor/call is median (p10-p90) tokens; n is sessions used for input/output/cost measures.')
        table = [cols]
        for h, x in rows:
            lb = '*' if x['fixed_per_1k_output']['output_lower_bound'] else ''
            table.append((h, _n(x['floor_per_call']['median']) + f" ({_n(x['floor_per_call']['p10'])}-{_n(x['floor_per_call']['p90'])})",
                          _p(x['fixed_share_of_input']['pct']) + f" (med {_p(x['fixed_share_of_input']['median_session_pct'])})",
                          _n(x['fixed_per_1k_output']['value']) + lb, (_p(next(iter(x['fixed_cost_share']['pct'].values()))) if len(x['fixed_cost_share']['pct']) == 1
                           else _by_currency(x['fixed_cost_share']['pct'], lambda v: f'{v:.1f}%')),
                          f"{_n(x['calls_per_session']['median'])} (p90 {_n(x['calls_per_session']['p90'])})",
                          f"{x['fixed_share_of_input']['n']}/{x['fixed_per_1k_output']['n']}/{x['fixed_cost_share']['n']}"))
        widths = [max(len(str(row[i])) for row in table) for i in range(len(cols))]
        lines += ['  '.join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip() for row in table]
        if any(x['fixed_per_1k_output']['output_lower_bound'] for _, x in rows):
            lines.append('* output is a lower bound (output_not_final observations), so fixed per 1k output is an upper bound.')
        for h, x in rows:
            gone = {k: v for k, v in x['excluded'].items() if v}
            if gone:
                lines.append(f"excluded {h}: " + '; '.join(f"{k}: " + ', '.join(f'{n} {r}' for r, n in sorted(v.items()))
                                                          for k, v in gone.items()))
            if x['subagents']['sessions']:
                lines.append(f"{h} subagents: {x['subagents']['matched']} matched to history by agent id, "
                             f"{x['subagents']['excluded']} excluded from the history join")
    lines += ['', f"Fixed context overhead; component tokens are estimates at {result['chars_per_token']} characters per token (~ marks an estimate; "
                         'a bracketed word on skill rows says how the characters were obtained: exact, or estimated, or heuristic).']
    if not result['harnesses']:
        lines.append(result.get('reason') or 'No overhead data; run with --refresh.')
    for h, r in result['harnesses'].items():
        f = r['floor']
        lines += ['', f"{h}: {r['sessions']} sessions ({r['subagent_sessions']} subagent); floor tokens n={f['n']} "
                      f"median={_n(f['median'])} p10={_n(f['p10'])} p90={_n(f['p90'])}"]
        if r['components_available'] is None:
            lines.append('  components: not supported for this harness (floor only; its logs do not record them)')
        elif not r['components_available']:
            looked = (' (looked for GEMINI.md, AGENTS.md, CLAUDE.md in each workspace and the global GEMINI.md; none exist or all are empty)'
                      if h == 'antigravity' else '')
            lines.append(f'  components: supported, but none found in the scanned sessions{looked}')
        for kind, c in r['components'].items():
            lines.append(f"  {kind:<20} n={c['n']:<5} median {_n(c['median_chars']):>9} chars  ~{_n(c['estimated_tokens']):>8} tokens (estimate)")
        if r['residual']['median_tokens'] is not None:
            lines.append(f"  {r['residual']['label']}: median ~{_n(r['residual']['median_tokens'])} tokens (estimate)")
        rc = r['recurring_cost']
        lines.append(f"  recurring re-read cost (total, depends on usage): {'unknown' if rc['cost'] is None else _by_currency(rc['cost'], lambda v: format(v, ',.2f'))}"
                     f" over {rc['sessions_priced']} priced sessions ({rc['sessions_unpriced']} unpriced); {rc['label']}")
        for u in r['skill_uses']:
            lines.append(f"  skill {u['name']:<24} uses={u['count']:<4} median {_n(u['median_chars']):>8} chars  ~{_n(u['estimated_tokens']):>7} tokens ({u['source']})")
        tool_rows = [t for t in (r.get('tool_context') or ()) if t['total_chars'] > 0]
        for t in tool_rows[:8]:
            lines.append(f"  tool  {t['tool']:<24} calls={t['calls']:<4} total  {_n(t['total_chars']):>8} chars  ~{_n(t['estimated_tokens']):>7} tokens (estimate)")
        silent = [t for t in (r.get('tool_context') or ()) if t['total_chars'] <= 0]
        if silent:
            lines.append(f"  {len(silent)} tools omitted: their output size is not logged (0 chars), e.g. "
                         + ', '.join(f"{t['tool']} ({t['calls']} calls)" for t in silent[:3]))
        if r['unidentified_skill_reads']:
            lines.append(f"  unidentified skill reads: {r['unidentified_skill_reads']} (heuristic; not a concrete skill path or body)")
    return '\n'.join(lines)


def _stored_stats(db, harness):
    """(stored sessions in the harness scope, newest start as stored text) from overhead_sessions only.

    Newest is compared as parsed instants, since stored timestamp text is not guaranteed to sort chronologically."""
    total, newest = 0, None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='overhead_sessions'").fetchone():
        return total, newest  # read-only open of a history that never ran `overhead --refresh`
    for h, ts in db.execute('SELECT harness, first_ts FROM overhead_sessions'):
        if harness not in (None, h):
            continue
        total += 1
        when = _moment(ts)
        if when is not None and (newest is None or when > newest[0]):
            newest = (when, ts)
    return total, newest[1] if newest else None


def _filters(args):
    parts = ([f'since {args.since}'] if args.since else []) + ([f'harness {args.harness}'] if args.harness else [])
    return ' for ' + ', '.join(parts) if parts else ''


def explain_empty(args, total, newest, skipped_roots, scanned):
    """(reason_code, text) for an overhead report with no harnesses; `total`/`newest` are scoped to --harness.

    Request history and overhead rows are populated separately: only `overhead --refresh` writes overhead rows."""
    scope = _filters(args)
    skipped = (f' No session root exists for {", ".join(skipped_roots)}, so those were not scanned.'
               if skipped_roots else '')
    if args.refresh and not total:
        if not scanned:
            return ('root_missing', 'Nothing was scanned: no session root exists for ' + ', '.join(skipped_roots)
                    + '. Request history is stored separately and does not provide overhead data.')
        return ('rescan_found_nothing',
                f'Rescanned {", ".join(scanned)} but found no sessions with overhead data{scope}. Request history is '
                'stored separately; those logs may lack the metadata overhead needs.' + skipped)
    if not total:
        return ('no_rows_stored',
                f'No overhead rows are stored{scope}. Request history is stored separately and `refresh`/`collect` do not '
                'write overhead data; run `tokenatlas overhead --refresh` to scan the harness logs.')
    plural = 'session is' if total == 1 else 'sessions are'
    after = (f'Stored overhead data ends at {newest}' if newest else 'Stored overhead sessions have no start time')
    if args.refresh:
        advice = 'The rescan did not add sessions in range; ' + ('widen --since' if args.since else 'check --harness') + '.'
    else:
        advice = ('Run `tokenatlas overhead --refresh` to store later sessions'
                  + ('; or use an earlier --since (include a UTC offset, e.g. +02:00).' if args.since else '.'))
    return ('filter_excludes_all',
            f'{total} overhead {plural} stored but none match{scope}. {after}. {advice}' + skipped)


def _root_exists(path):
    try:
        return Path(path).exists()
    except OSError:
        return False


def run(args):
    """`overhead` command: optional rescan of the default roots, then the report; returns the exit status."""
    from tokenatlas import why
    from tokenatlas.cli_contract import NotFound, emit, iso_date
    since=iso_date(args.since,'since').isoformat() if args.since else None  # args.since keeps the user's text for messages
    from tokenatlas.history import History
    if not args.refresh and not args.db.expanduser().is_file():
        raise NotFound('history database does not exist; run refresh or overhead --refresh first')
    roots = {h: [why.harness_root(h)[0]] for h in ('claude', 'codex', 'pi', 'opencode', 'gemini')}
    roots['antigravity'] = list(why.antigravity_roots())
    scanned, skipped = [], []
    with History(args.db, read_only=not args.refresh) as history:
        db = history.connection
        if args.refresh:
            for h in (args.harness,) if args.harness else HARNESSES:
                existing = [Path(r) for r in roots[h] if _root_exists(r)]
                if existing:
                    with progress.step(f'Scan {h}'):
                        sessions = []
                        for r in existing:
                            sessions.extend(scan(h, r))
                        db.execute('BEGIN')
                        save(db, h, sessions)
                    scanned.append(h)
                else:
                    skipped.append(h)
        db.execute('BEGIN')
        total, newest = _stored_stats(db, args.harness)
        with progress.step('Summarize overhead'):
            result = summarize(db, since=since, harness=args.harness, records=history.records)
        db.rollback()
    progress.finish()
    if not result['harnesses']:
        code, text = explain_empty(args, total, newest, skipped, scanned)
        result['reason_code'], result['reason'] = code, text
        if args.json:
            print('overhead: ' + text, file=sys.stderr)
    if args.json:emit('overhead',result)
    else:print(render(result))
    return 0
