"""python -m tokenatlas: local refresh, report, and doctor."""
import gc
import hashlib
import json
import os
import sqlite3
import re
import sys
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tokenatlas import window as window_mod
from tokenatlas.cli_contract import LOCAL as _LocalZone, EXAMPLES, Parser, CLIError, NotFound, NoData, configure_json, emit, error, iso_date
from tokenatlas import __version__
from tokenatlas import harnesses, cloud_sync, progress, shared, statusline, usage_profiles
from tokenatlas.terminal import terminal_safe
from tokenatlas.resume import resume_command,shell_command as _shell_command
# The heavy modules (history, report, insights, pricing, why, ...) are imported where they are used, so `tokenatlas statusline`, which Claude Code
# runs on every status update, starts without them.

DEFAULT_TIMEZONE='Europe/Stockholm'
FILTERS=('start','end','harness','project','session','turn','model','effort','provider','agent')


def aggregate(results):
    """Fold per-root refresh results: summed counters, worst status, and the per-root list."""
    order=('ok','partial','missing')
    total={k:sum(r[k] for r in results) for k,v in results[0].items() if type(v) is int}
    return dict(harness=results[0]['harness'],status=max((r['status'] for r in results),key=lambda s:order.index(s) if s in order else len(order)),
                last_attempt=max(r['last_attempt'] for r in results),errors=[e for r in results for e in r['errors']],
                coverage_complete=False,roots=results,**total)


def parse_duration(text):
    """'90s', '30m', '1h' or '2d' to seconds."""
    found=re.fullmatch(r'(\d+)([smhd])',text)
    if not found:raise ValueError(f'invalid duration {text!r}; use e.g. 90s, 30m, 1h or 2d')
    return int(found[1])*{'s':1,'m':60,'h':3600,'d':86400}[found[2]]


def _open_in_browser(path):
    where=f'could not open a browser; the report is at {path}'
    try:opened=webbrowser.open(Path(path).resolve().as_uri())
    except webbrowser.Error as exc:raise CLIError(f'{where} ({exc})',1) from exc
    if not opened:raise CLIError(where,1)


def _ago(seconds):
    seconds=max(0,int(seconds))
    for unit,size in (('day',86400),('h',3600),('min',60)):
        if seconds>=size:
            n=seconds//size
            return f'{n} {unit}'+('s' if unit=='day' and n!=1 else '')
    return f'{seconds} s'


def _show(path, print_path=False, json_mode=False):
    """Open an existing report as it is: the history is not opened, nothing is refreshed or rebuilt."""
    if not path.is_file():raise NotFound(f'no report at {path.absolute()}; build one with: tokenatlas open')
    age=max(0.0,time.time()-path.stat().st_mtime)  # a file dated in the future reads as just built
    if print_path or os.environ.get('TOKENATLAS_NO_BROWSER')=='1':
        if json_mode:emit('show', {'html':str(path.absolute()), 'shown':False, 'age_seconds':int(age)})
        else:print(path.absolute())
        return 0
    _open_in_browser(path)
    print(f'Report: {path.absolute()} (built {_ago(age)} ago; tokenatlas open refreshes it)',file=sys.stderr)
    emit('show', {'html':str(path.absolute()),'shown':True,'age_seconds':int(age)})
    return 0


def _output_path(path,db):
    """Expanded HTML path; refuses the history database itself, also through a hard or symbolic link."""
    path,db=Path(path).expanduser(),Path(db).expanduser()
    if path.resolve()==db.resolve() or (path.exists() and db.exists() and os.path.samefile(path,db)):
        raise ValueError('HTML output must not replace the history database')
    return path


def _spec(privacy,timezone,granularity,filters,lang='auto'):
    return {'privacy':privacy,'timezone':timezone,'granularity':granularity,'lang':lang,'filters':{k:filters.get(k) for k in FILTERS}}


def _usage_profile(db):
    """Profile preferences participate in report identity and payload."""
    return usage_profiles.load(db)


def _budgets(db,table,records_fn):
    """The derived quota budgets (budget.py) for a report: [] without any, which leaves the report and its reuse state exactly as before."""
    from tokenatlas import budget
    return budget.public(budget.load_derived(budget.path_for(db),table=table,records_fn=records_fn))


def _present(root):
    """False only when the root is definitely not there; an unreadable or wrong-type one is present and fails in refresh."""
    try:os.stat(root)
    except (FileNotFoundError,NotADirectoryError):return False
    except OSError:return True
    return True


def _with_problems(entry,problems):
    """Add Cowork traversal errors to a Claude refresh result and make it at least partial."""
    order=('ok','partial','missing','error')
    rank=lambda s:order.index(s) if s in order else len(order)
    return dict(entry,errors=[*entry.get('errors',[]),*problems],status=max(entry['status'],'partial',key=rank)) if problems else entry


def _refresh_roots(history,name,found):
    """Refresh every root of one harness; one result is returned as is, several are aggregated."""
    results=[history.refresh(name,r) for r in found]
    return (results[0] if len(results)==1 else aggregate(results)) if results else {'harness':name,'status':'ok','errors':[]}


def _sync_cloud(history,db):
    """Pull the cloud service and import what came; Claude, Antigravity and Codex Cloud roots are imported when present. Raises CloudSyncError when it cannot."""
    from tokenatlas import cloud_sync
    order=('ok','partial','missing','error')
    rank=lambda s:order.index(s) if s in order else len(order)
    with progress.step('Pull cloud sessions'):
        pulled=cloud_sync.pull(db)
    with progress.step('Refresh cloud root'):
        imported=history.refresh('claude',Path(pulled['root']))
    extra={}
    status=imported['status']
    if pulled.get('antigravity_root') and Path(pulled['antigravity_root']).is_dir():
        with progress.step('Refresh Antigravity cloud root'):
            ag_imported=history.refresh('antigravity',Path(pulled['antigravity_root']))
        extra['antigravity_refresh']=ag_imported
        status=max(status,ag_imported['status'],key=rank)
    if pulled.get('codex_root') and Path(pulled['codex_root']).is_dir():
        with progress.step('Refresh Codex cloud root'):
            cx_imported=history.refresh('codex',Path(pulled['codex_root']))
        extra['codex_refresh']=cx_imported
        status=max(status,cx_imported['status'],key=rank)
    with progress.step('Update statusline cache'):statusline.refresh_cache(history)
    return dict(pulled,status=status,refresh=imported,**extra)


def refresh_all(history):
    """Refresh every harness from its default roots; absent ones are reported, an OSError only fails its own harness. Then rewrites the statusline cache."""
    from tokenatlas import why
    roots={h:why.harness_root(h)[0] for h in harnesses.NAMES}
    order=('ok','partial','missing','error')
    rank=lambda s:order.index(s) if s in order else len(order)
    entries,worst=[],'ok'
    for name,root in roots.items():
        try:
            # Claude: main root, then each Cowork transcript root (macOS; absent elsewhere and simply skipped).
            cowork,problems=why.cowork_scan() if name=='claude' else ([],[])
            candidates = [root, *cowork]
            if name == 'codex':
                candidates = why.codex_roots()
            elif name == 'antigravity':
                candidates = why.antigravity_roots()
            found=[r for r in candidates if _present(r)]
            if not found and not problems:
                entries.append({'harness':name,'status':'absent'});continue
            with progress.step(f'Refresh {name}') as shown:
                entry=_refresh_roots(history,name,found)
                entry=_with_problems(entry,problems)
                shown.failed=entry['status']!='ok'  # a missing root or a partial import ends as failed, not ✓
        except OSError as exc:
            entry={'harness':name,'status':'error','errors':[f'{type(exc).__name__}: {exc}']}
        entries.append(entry)
        worst=max(worst,entry['status'],key=rank)
    with progress.step('Record project roots'):history.update_project_roots()  # git facts for new directories, while they exist (TOKEN-187)
    statusline.refresh_cache(history)
    return {'status':worst,'harnesses':entries}


def _plural(n,one,many=None):
    return f"{n:,} {one if n==1 else many or one+'s'}"


def _context_activity_parts(inputs, act, out):
    parts=[_plural(inputs['count'],'input')] if isinstance(inputs.get('count'),int) and inputs['count'] else []
    for k,u in (('shell',()),('edits',('edit',)),('web',()),('subagents',('subagent',))):
        val=act.get(k)
        if isinstance(val,int) and val:
            parts.append(f'{val:,} {k}' if k in ('shell','web') else _plural(val,*u))
    if out.get('prs'):parts.append('PRs '+', '.join(out['prs']))
    if out.get('commits'):parts.append('commits: '+out['commits'][0])
    return parts


def context_lines(ctx,text=None):
    """Up to four indented lines of a stored turn context, unknown parts omitted: title (else the initiating input, else the stored
    preview), place, counts and outcomes, final message."""
    inputs,act,out=ctx.get('inputs') or {},ctx.get('activity') or {},ctx.get('outcomes') or {}
    repo=(ctx.get('repository') or '').rstrip('/').replace(':','/').rsplit('/',1)[-1].removesuffix('.git')
    place='/'.join(filter(None,(repo,ctx.get('branch'))))
    cwd=Path(ctx['cwd']).name if ctx.get('cwd') else ''
    lines=[ctx.get('title') or inputs.get('first') or text,' · '.join(filter(None,(place,cwd))),' · '.join(_context_activity_parts(inputs,act,out))]
    final=ctx.get('final')
    if final:lines.append('final: '+(final if len(final)<=120 else final[:119].rstrip()+'…'))
    return ['    '+x for x in lines if x]


LONG_SPAN_SECONDS=86400


def _long_span_note(p):
    """' · spans N days, includes M child requests from K subagents' for a turn that rolls up child sessions over a day or more (TOKEN-220); accounting unchanged."""
    duration,subs=p.get('duration_s'),p.get('rolled_up_requests') or 0
    if not subs or not isinstance(duration,(int,float)) or duration<LONG_SPAN_SECONDS:return ''
    return f" · spans {duration/86400:.1f} days, includes {_plural(subs,'child request')} from {_plural(p.get('rolled_up_subagents') or 0,'subagent')}"


def _scope_bounds(everything,harness=None,project=None,provider=None,provider_aliases=None):
    """(first_event, last_event) over the records of the --harness/--project/--provider scope (the whole history without them)."""
    return window_mod.event_bounds(_select_records(everything,None,None,harness,project,provider=provider,provider_aliases=provider_aliases) if (harness or project or provider) else everything)


def _no_data(first,last,zone,hint=None,scope=None):
    """NoData for an empty range: when the history (within `scope`, a {'harness':..,'project':..,'provider':..} filter) has data elsewhere, say where it is
    (TOKEN-251) and carry first/last_event in JSON error.details; when the filter itself matches nothing, say so."""
    if not last:
        named={k:v for k,v in (scope or {}).items() if v}
        if named:return NoData('No data for this filter at all ('+', '.join(f'{k} {v}' for k,v in named.items())+').','Remove --harness/--project/--provider or check the name.',{'first_event':None,'last_event':None,'filter_matches_nothing':True})
        return NoData()
    return NoData(window_mod.empty_message(first,last,zone),hint or 'Pass --start/--end around the dates above, or remove filters.',{'first_event':first,'last_event':last})


def top_header(result,window):
    """One line naming what top ranks over: the range (UTC unless an offset was given), where it sits in the history and the zone the times below use."""
    span=(f"{window['start'] or 'first request'} to {window['end'] or 'now'}" if window.get('start') or window.get('end') else 'all history')
    seen=f" (data {window_mod.day(window['first_event'],ZoneInfo('UTC'))} to {window_mod.day(window['last_event'],ZoneInfo('UTC'))})" if window.get('last_event') else ''
    return (f"Top {len(result['prompts'])} turns by {window['by']} · {span}{seen} · {window['range_timezone']}; times below in {window['display_timezone']} "
            f"(--start/--end without an offset read as {window['range_timezone']})")


def render_top(result,texts=None,contexts=None,window=None):
    """Compact table of ranked turns; cost is list-price, '≥' when some requests could not be priced. Stored context or preview goes on indented lines."""
    from tokenatlas import credits as credit_rates, limits, quota_share, subscriptions
    zone=ZoneInfo(DEFAULT_TIMEZONE)
    rows=[('#','when','harness','project','plan','models','req','sub','Mtok','cost')]  # a Codex/OpenAI turn with a credit rate adds its credit equivalent to the cost cell; the resume command goes on its own line
    for i,p in enumerate(result['prompts'],1):
        cost='n/a' if p['cost'] is None else ('' if p['cost_complete'] else '≥')+f"${p['cost']:.2f}"
        if p.get('credits') is not None:cost+=f" ({'≥' if p['credits_lower_bound'] else '≈'} {credit_rates.fmt(p['credits'])} credits)"
        when=datetime.fromisoformat(p['first_ts']).astimezone(zone).strftime('%Y-%m-%d %H:%M')
        rows.append((str(i),when,p['harness'],p['project_label'] or '-','–' if p['harness'] in subscriptions.NO_PLAN_HARNESSES and p.get('plan')=='unknown' else subscriptions.label(p.get('plan')),
                     ','.join(p['models']) or '-',str(p['requests']),
                     str(p['subagents']),f"{p['total_tokens']/1e6:.2f}",cost))
    widths=[max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines=['  '.join(c.ljust(w) for c,w in zip(r,widths)).rstrip() for r in rows]
    shown=[]
    for line,p in zip(lines[1:],result['prompts']):
        key=(p['harness'],p['session'],p['turn_id']);shown.append(line+(' · interrupted' if p.get('interrupted') else '')+_long_span_note(p)+('  ['+limits.badge(p['limit_hit'])+']' if p.get('limit_hit') else ''))
        if p.get('quota_share'):shown.append('    quota: '+quota_share.line(p['quota_share'],p['harness']))  # own line: the table columns stay aligned whatever the suffix length
        text=(texts or {}).get(key)
        if (contexts or {}).get(key):shown+=context_lines(contexts[key],text)
        elif text:shown.append('    '+text)
        # validated and quoted (resume.resume_command); the stored context's directory when the turn's own row has none
        command=p.get('resume') or resume_command(p['harness'],p['session'],((contexts or {}).get(key) or {}).get('cwd'))
        if command:shown.append('    resume: '+command)
    lines=[lines[0],*shown]
    if window:lines.insert(0,top_header(result,window))
    if any(p.get('quota_share') or not p.get('cost_complete') or p.get('credits') is not None for p in result['prompts']):lines.append('legend: ≥ lower bound (some requests unpriced or the share is a floor) · ~ observed from a limit reading · ≈ estimate')
    if len(result['prompts'])<result['total_prompts']:lines.append(f"showing {len(result['prompts'])} of {result['total_prompts']} turns")
    return '\n'.join(lines)


def _render_plan_facts(facts):
    """Render the additive plan partition in the insights text output."""
    lines=['', 'Subscriptions by plan:']
    for plan in facts.get('plans', ()):
        cost='n/a' if not plan['priced'] else ('≥' if plan.get('lower_bound') else '') + f"${plan['cost']:.2f}"
        lines.append(f"  {plan['label']}: {plan['observations']:,} observations; {plan['turns']:,} turns; "
                     f"priced cost {cost}; unknown {plan['unpriced']:,}")
    if facts.get('note'):
        lines.append(f"  {facts['note']}")
    return '\n'.join(lines)


def _state_base():
    return Path(os.environ.get('XDG_STATE_HOME',Path.home()/'.local/state'))


def _reopen(path,db,always=False):
    """The command that reopens exactly this report: `tokenatlas open` (with --db/--html when they are not the defaults). For a report
    written by `report`, only when it is open's own default file (open reuses it); otherwise None: open would rebuild it with other options."""
    home=_state_base()/'tokenatlas'
    default_db_path,default_html=home/'history.sqlite3',Path(db).expanduser().absolute().parent/'report.html'
    if not always and Path(path).absolute()!=default_html:return None
    cmd=['tokenatlas']
    if Path(db).expanduser().absolute()!=default_db_path.absolute():cmd+=['--db',str(Path(db).expanduser().absolute())]
    cmd.append('open')
    if Path(path).absolute()!=default_html:cmd+=['--html',str(Path(path).absolute())]
    return _shell_command(cmd)


def default_db():
    """Default history path; one-time move of the pre-rename agentmon directory (never used with --db)."""
    base=_state_base()
    new,old=base/'tokenatlas',base/'agentmon'
    if old.is_dir():
        if new.exists():
            print(f'warning: {old} left in place; using {new}',file=sys.stderr)
        else:
            os.rename(old,new)
            print(f'moved history from {old} to {new}',file=sys.stderr)
    return new/'history.sqlite3'


def _visible(history,db,records=None,ranked=None,assigned=None,table=None,ranked_choice=None):
    """(texts, contexts) a private report may embed (the current global top k); the history is read only when a store exists."""
    from tokenatlas import pricing, prompt_store
    store=prompt_store.store_path(db)
    if not os.path.lexists(store):return {},{}
    return prompt_store.visible_all(store,history.records() if records is None else records,table or pricing.load_prices(),ranked=ranked,assigned=assigned,ranked_choice=ranked_choice)


def _store_token(db):
    from tokenatlas import prompt_store
    return prompt_store.store_token(prompt_store.store_path(db))


def _budget_token(db):
    from tokenatlas import budget
    path = budget.path_for(db)
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()[:32]


def _record_matches_time(r, start, end):
    if start is None and end is None:return True
    ts=datetime.fromisoformat(r['ts'])
    if start is not None and ts < start:return False
    return end is None or ts < end


def _record_matches_fields(r, harness, project, raw_session, turn, want_provider, aliases, extra):
    if harness is not None and r['harness'] != harness:return False
    if project is not None and r.get('project_id') != project:return False
    if raw_session is not None and r.get('session') != raw_session:return False
    if turn is not None and r.get('turn_id') != turn:return False
    if want_provider is not None and aliases.get(r.get('provider'), r.get('provider')) != want_provider:return False
    return all(r.get(k) == v for k, v in extra.items())


def _select_records(records, start=None, end=None, harness=None, project=None, session=None, turn=None, provider_aliases=None, **filters):
    """Apply History.records' selection semantics to an already loaded history; provider filters normalize through provider_aliases."""
    session_harness, raw_session = None, session
    if isinstance(session, str):
        prefix, separator, candidate = session.partition(':')
        if separator and prefix in harnesses.NAMES:
            session_harness, raw_session = prefix, candidate
    if harness is not None and session_harness is not None and harness != session_harness:
        return []
    harness = harness or session_harness
    provider_filter = filters.pop('provider', None)
    aliases = provider_aliases or {}
    want_provider = aliases.get(provider_filter, provider_filter) if provider_filter is not None else None
    extra = {k: v for k, v in filters.items() if v is not None}
    return [r for r in records
            if _record_matches_time(r, start, end)
            and _record_matches_fields(r, harness, project, raw_session, turn, want_provider, aliases, extra)]


def _resolved(history, records):
    """Records with their project resolved (projects.py, TOKEN-187): one project per repository, buckets for Cowork, subagent and scratch
    directories. The resolver is kept on the history object so a --project value can be mapped to the project id (_project_arg)."""
    from tokenatlas import projects
    aliases = usage_profiles.load(history.path).get('project_aliases')
    history.project_resolver = projects.apply(records, history.project_roots(), project_aliases=aliases)
    return records


def _project_arg(history, value):
    """The project id a --project value names: a project id, a saved directory or a project label (projects.canonical)."""
    from tokenatlas import projects
    return projects.canonical(value, getattr(history, 'project_resolver', None))


def _plan_history(history):
    """Resolve dated subscription metadata over requests and quota events together. Within one shared scope (shared.py) an unchanged
    history is loaded once: collect's top and report steps read the same records. Callers treat them as read-only."""
    from tokenatlas import projects, subscriptions
    row=history.connection.execute('SELECT value FROM meta WHERE key=?',(projects.META_KEY,)).fetchone()
    profile=usage_profiles.load(history.path)
    key=(str(history.path),history.revision,history.revision_token,row[0] if row else None,json.dumps(profile.get('plans'),sort_keys=True),json.dumps(profile.get('project_aliases'),sort_keys=True))
    def load():
        records=history.records()
        progress.note('resolving projects')
        records=_resolved(history,records)
        progress.note('sorting')
        records.sort(key=lambda r:(r['ts'],r['harness'],r['id']))  # the report's row order (build_report), so the report can reuse what top derived from this list
        progress.note('limit events')
        events=history.limit_events()
        progress.note('subscriptions')
        annotated,events=subscriptions.annotate_with_events(records,events)
        subscriptions.apply_profile(annotated,usage_profiles.load(history.path))  # configured plans, like the report (TOKEN-250)
        return annotated,events,history.project_resolver
    records,events,resolver=shared.history(key,load)
    history.project_resolver=resolver
    return records,events


def _hits(history,records,events=None,assigned=None):
    """Limit hits over the whole history's records (a report's filters never shrink the window a hit is explained from)."""
    from tokenatlas import limits, pricing, subscriptions
    annotated, seen = subscriptions.annotate_with_events(records, history.limit_events() if events is None else events)
    if events is not None and all(a is b for a, b in zip(annotated, records)) and all(a is b for a, b in zip(seen, events)):
        annotated, seen = records, events  # already annotated: the same objects, so top's hits are reused within a shared scope
    return shared.call(limits.limit_hits,annotated,seen,shared.call(pricing.load_prices,None),assigned=assigned)  # no shortcut: a full window with no reached type is a hit too


def _auto_budgets(history,db,table,records=None,hits=None,snapshots=None,keep=None,events=None):
    """(automatic budgets, skipped counts) from the whole history: limit hits and Claude statusline readings (budget.auto_budgets, #116). Computed, never stored."""
    from tokenatlas import budget, quota_share
    with progress.step('Automatic budgets'):
        if records is None:records, events=_plan_history(history)
        else:
            from tokenatlas import subscriptions
            annotated, seen=subscriptions.annotate_with_events(records,history.limit_events() if events is None else events)
            if not (events is not None and all(a is b for a,b in zip(annotated,records)) and all(a is b for a,b in zip(seen,events))):records, events=annotated, seen  # else the same objects: shared results stay reusable
        if hits is None:hits=_hits(history,records,events)
        claude_path=_claude_quota(db)
        if snapshots is None:snapshots=quota_share.snapshots_from_records(records,events=events,claude=claude_path)
        desktop=quota_share.read_claude_desktop(claude_path)
        return shared.call(budget.auto_budgets,records,hits,snapshots,table,*(() if keep is None else (keep,)),desktop_readings=desktop)


def _claude_quota(db):
    """The Claude quota snapshot file next to the history database when it exists (recorded by default by `tokenatlas statusline`), else None."""
    path=statusline.quota_path(db)
    return path if path.is_file() else None


def _quota_snapshots(db):
    """The non-Claude quota snapshot sidecar next to the history database when it exists, else None."""
    path=statusline.snapshot_path(db)
    return path if path.is_file() else None


def _quota_token(db):
    from tokenatlas import quota_share
    return quota_share.claude_token(statusline.quota_path(db))


QUOTA_SILENCE_DAYS = 2  # Claude requests this long after the newest quota snapshot make recording look broken or bypassed (TOKEN-218)


def _maybe_set_quota_silence(status, after, newest, last):
    if not (after and newest and status.get('recording_configured') is not False and not status.get('file_problem')):return
    if last is None:return
    gap=(datetime.fromisoformat(newest)-datetime.fromisoformat(last)).total_seconds()
    if gap<=QUOTA_SILENCE_DAYS*86400:return
    where=', '.join(f'{k} {v}' for k,v in status['claude_entrypoints_after_last_snapshot'].items())
    status['silence']=(f"no Claude quota snapshot since {last[:10]}, but {len(after)} Claude requests were logged until {newest[:10]} ({where}). "
        'The statusline does not run in the Claude desktop app, in cloud sessions or in claude -p, so those runs record no quota; automatic budgets and limit shares rest on older windows '
        'and the percentage Claude shows now also counts usage that is not in these logs. Run `tokenatlas quota show --used PCT` with the percentage from the app to see the gap.')


def _quota_silence(status, records, machine=None):
    """Adds `claude_requests_after_last_snapshot`, `last_claude_request`, `claude_entrypoints_after_last_snapshot` and `silence` (a warning string, only when it
    applies) to the doctor's claude_quota block. The statusline does not run in the Claude desktop app's Code tab, in cloud sessions or in `claude -p`, so a person
    who moved there has Claude requests but no quota readings, and every automatic budget and share rests on old windows. `records` are the recent requests."""
    from tokenatlas import prompts
    claude=[r for r in records if r['harness']=='claude' and (machine is None or r.get('machine') in (None,machine))]
    last_req=max((prompts._t(r['ts']) for r in claude),default=None)
    last=status.get('last_snapshot')
    last_dt=prompts._t(last) if last is not None else None
    after=[r for r in claude if last_dt is None or prompts._t(r['ts'])>last_dt]
    counts={}
    for r in after:
        k=r.get('origin') or r.get('entrypoint') or 'unknown'
        counts[k]=counts.get(k,0)+1
    status['claude_requests_after_last_snapshot']=len(after)
    status['claude_entrypoints_after_last_snapshot']=dict(sorted(counts.items(),key=lambda kv:(-kv[1],kv[0]))[:5])
    newest=None if last_req is None else last_req.isoformat()
    status['last_claude_request']=newest
    _maybe_set_quota_silence(status,after,newest,last)
    return status


def _quota_status(db):
    """doctor: Claude quota recording. `recording_configured` is true when the Claude Code statusline command is tokenatlas's and recording is not opted out
    (--no-record-quota or TOKENATLAS_NO_QUOTA); false when it is not tokenatlas's or recording is disabled; "unknown" when no settings file can be read; `snapshots_file` is present/absent, with the snapshot count,
    unreadable lines, the last snapshot and its age."""
    from tokenatlas import quota_share
    path=statusline.quota_path(db)
    state=statusline.recording_state()
    configured=None if state=='unknown' else state=='enabled'
    problem=statusline.quota_file_problem(path)
    out=dict(recording_configured='unknown' if configured is None else configured,statusline_state=state,settings_file=str(statusline.settings_path()),path=str(path),
             snapshots_file='present' if path.is_file() else 'absent',file_problem=problem,snapshots=0,malformed=0,last_snapshot=None,last_snapshot_age=None,
             note='snapshots exist only while a Claude Code UI session with this statusline is open; claude -p, SDK runs, claude.ai chat, the Claude desktop app and cloud sessions are not recorded')
    if path.is_file():
        rows,bad=quota_share.read_claude(path)
        last=max((r[0] for r in rows),default=None)
        out.update(snapshots=len(rows),malformed=bad,last_snapshot=None if last is None else last.isoformat(),
                   last_snapshot_age=None if last is None else max(0,int((datetime.now(ZoneInfo('UTC'))-last).total_seconds())))
    if problem:out['hint']=f'recording is skipped: the snapshot file {problem}'
    elif state=='foreign':out['warning']='the Claude Code statusline is not tokenatlas\'s, so no quota snapshots can be recorded; see tokenatlas statusline --setup'
    elif state=='disabled':out['warning']='quota recording is disabled (--no-record-quota or TOKENATLAS_NO_QUOTA); Claude turns get no limit share without snapshots'
    elif state=='unknown':out['hint']='Claude Code settings could not be read; recording is on by default when the statusline is tokenatlas\'s (tokenatlas statusline --setup)'
    return out


def _counts(contexts):
    """{key: input count}: input counts of private contexts (never given to a shared report); None when there are none."""
    found={k:c['inputs']['count'] for k,c in contexts.items() if isinstance(c.get('inputs'),dict) and isinstance(c['inputs'].get('count'),int)}
    return found or None


def _printing(done):
    """print that first closes the live progress line, for code that prints its own results."""
    def out(*a,**k):done();print(*a,**k)
    return out


def _statusline_dispatch(argv):
    """Exit code when argv is `[--db PATH] statusline ...`, else None; decided before the full parser (and the heavy imports) is built."""
    db,rest=None,list(argv)
    if rest[:1]==['--db'] and len(rest)>1:db,rest=Path(rest[1]),rest[2:]
    elif rest[:1] and rest[0].startswith('--db='):db,rest=Path(rest[0][5:]),rest[1:]
    return statusline.run(rest[1:],db) if rest[:1]==['statusline'] else None


def main(argv=None):
    """Run the CLI; the progress indicator it started (see progress.py) is closed on every exit, even an exception or Ctrl-C."""
    outer=progress.current()
    collecting=gc.isenabled()
    gc.disable()  # a command builds a few hundred thousand long-lived dicts and then only reads them: every full collection would rescan them all (TOKEN-189)
    raw=list(sys.argv[1:] if argv is None else argv)
    rest=raw[2:] if raw[:1]==['--db'] else raw[1:] if raw[:1] and raw[0].startswith('--db=') else raw
    command=rest[0] if rest and rest[0] in EXAMPLES else 'cli'
    try:
        with shared.scope():return _main(raw)  # one command prices and loads once; collect keeps one scope over its steps
    except ZoneInfoNotFoundError as exc:
        return error(command,CLIError(f'Unknown IANA timezone: {exc}'), '--json' in raw)
    except Exception as exc:
        return error(getattr(exc, 'command', None) or command, exc, '--json' in raw)
    finally:
        if collecting:gc.enable()
        if outer is progress.NOOP:progress.stop()


def _add_report_parser(commands):
    report=commands.add_parser('report',help='Report saved observations without rereading source logs.')
    report.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    report.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    report.add_argument('--granularity',choices=('day','hour','minute'),default='day')
    report.add_argument('--timezone',default=DEFAULT_TIMEZONE)
    report.add_argument('--harness',choices=harnesses.NAMES)
    report.add_argument('--project',help='A project: its id, a saved directory or its label (worktrees and subdirectories roll up to their repository).')
    report.add_argument('--session')
    report.add_argument('--turn')
    report.add_argument('--model',help='Exact model ID.')
    report.add_argument('--effort')
    report.add_argument('--provider')
    report.add_argument('--agent')
    report.add_argument('--html',type=Path,help='Write a standalone interactive offline HTML report.')
    report.add_argument('--private',action='store_true',help='Keep project labels and session IDs in HTML; default HTML uses pseudonyms.')
    report.add_argument('--if-changed',action='store_true',help='With --html: skip when the history revision matches the existing report.')
    report.add_argument('--max-age',help='With --html: skip when the existing report is younger than this (90s, 30m, 1h, 2d).')
    report.add_argument('--lang',choices=('auto','sv','en'),default='auto',help='With --html: report language; auto uses the saved view language, then the browser (Swedish for sv, otherwise English).')
    report.add_argument('--no-activity',action='store_true',help='With --html: skip local-log tool, skill, and lines-of-code activity scanning.')
    report.add_argument('--records',action='store_true',help='Include per-observation counters and source-file references. Reports contain private local paths.')


def _add_quota_parsers(commands):
    quota=commands.add_parser('quota',help='Your plan size: a manual budget or calibration readings turn list price into a share of a limit (kept in quota-budget.json next to the history, 0600; nothing leaves the machine).').add_subparsers(dest='quota',required=True)
    cal=quota.add_parser('calibrate',help='Store a reading copied from /usage (Claude Code) or the Codex limits display, with the list price tokenatlas saw in that window.')
    cal.add_argument('--harness',choices=('claude','codex'),required=True)
    cal.add_argument('--window',choices=('5h','7d'),required=True)
    cal.add_argument('--used',required=True,help='Used percentage as shown, e.g. 52%%.')
    cal.add_argument('--resets',help='When the window resets, as shown, e.g. "2026-10-09 21:00" (machine-local time unless an offset is given). Claude: anchors the window [resets - window, reading]; omitted, the window is the trailing 5h/7d and the reading is marked approximate. Codex: the window is always the trailing 5h/7d (Codex windows roll); --resets is only recorded.')
    cal.add_argument('--plan',help='Codex only: the plan this reading is for (e.g. pro, plus, team); default the plan seen in the window or on the latest Codex observation, and an error when several plans were active in the window. Readings and budgets are kept per plan, so another account or plan never mixes in.')
    cal.add_argument('--at',help='When you read it (ISO; default now).')
    setb=quota.add_parser('set',help='Store a budget you know: the list-price size of a window in USD.')
    setb.add_argument('--harness',choices=('claude','codex'),required=True)
    setb.add_argument('--window',choices=('5h','7d'),required=True)
    setb.add_argument('--plan',help='Codex only: the plan this budget is for; without it the budget fits any Codex plan that has none of its own.')
    setb.add_argument('--budget-usd',type=float,required=True)
    show=quota.add_parser('show',help='List the readings and budgets and the budget derived per harness and window.')
    show.add_argument('--json',action='store_true')
    show.add_argument('--keep',type=int,default=8,help='Ignore readings older than this many windows (default 8).')
    show.add_argument('--used',help='Compare with the percentage the vendor shows now (e.g. 43%%): prints the list price logged in that window, the share the budget in use gives and the part not in the logs. Read-only, nothing is stored.')
    show.add_argument('--harness',choices=('claude','codex','antigravity'),default='claude',help='With --used: the harness (default claude).')
    show.add_argument('--bucket',choices=('gemini','third_party'),help='With --used, Antigravity only: quota bucket (gemini or third_party).')
    show.add_argument('--window',choices=('5h','7d'),default='7d',help='With --used: the window (default 7d).')
    show.add_argument('--resets',help='With --used: when the window resets, as shown (see calibrate); without it the window is the trailing one and the comparison is approximate.')
    show.add_argument('--plan',help='With --used, Codex only: the plan the reading is for.')
    show.add_argument('--at',help='With --used: when you read it (ISO; default now).')
    qhist=quota.add_parser('history',help='Historical 5-hour and weekly plan usage windows with feature, surface, token, and list-price breakdowns.')
    qhist.add_argument('--days',type=int,help='Only windows resetting or observed within the last N days (default: all recorded windows).')
    qhist.add_argument('--harness',choices=harnesses.plan_meter_names(),help='Harness to select; omitted includes all supported harnesses.')
    qhist.add_argument('--timezone',help='IANA timezone for window timestamps (default: this machine\'s).')
    qhist.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    qhist.add_argument('--titles',action='store_true',help='Also read each window\'s top thread titles from your local logs (falling back to the first genuine user prompt). Printed only, never stored; cloud sessions have none.')
    forget=quota.add_parser('forget',help='Delete readings and budgets (all, or one harness and/or window).')
    forget.add_argument('--harness',choices=('claude','codex'))
    forget.add_argument('--window',choices=('5h','7d'))
    qsnap=quota.add_parser('snapshot',help='Record a 5h/7d quota snapshot (Claude -> claude-quota.jsonl; Antigravity/Codex -> quota-snapshots.jsonl).')
    qsnap.add_argument('--harness',choices=('claude','antigravity','codex'),default='claude')
    qsnap.add_argument('--bucket',choices=('gemini','third_party'),help='Antigravity quota bucket (gemini or third_party).')
    qsnap.add_argument('--plan',help='Codex plan name (e.g. team, pro, plus).')
    qsnap.add_argument('--5h',dest='pct_5h',help='5-hour used percentage, e.g. 7 or 7%%.')
    qsnap.add_argument('--7d',dest='pct_7d',help='7-day used percentage, e.g. 59 or 59%%.')
    qsnap.add_argument('--remaining-5h',dest='rem_5h',help='5-hour remaining percentage (converted to used = 100 - remaining).')
    qsnap.add_argument('--remaining-7d',dest='rem_7d',help='7-day remaining percentage (converted to used = 100 - remaining).')
    qsnap.add_argument('--resets-5h',help='When the 5-hour window resets (ISO or YYYY-MM-DD HH:MM).')
    qsnap.add_argument('--resets-7d',help='When the 7-day window resets (ISO or YYYY-MM-DD HH:MM).')
    qsnap.add_argument('--session',help='Optional session id to associate with the snapshot.')
    qsnap.add_argument('--at',help='Observation timestamp (ISO; default now).')


def _add_plan_profile_parsers(commands):
    plan=commands.add_parser('plan',help='Set the plan label used for report summaries; no provider account data is read.')
    plan_sub=plan.add_subparsers(dest='plan_action',required=True)
    plan_set=plan_sub.add_parser('set',help='Set a manually known plan label.')
    plan_set.add_argument('--harness',choices=('claude','antigravity'),required=True)
    plan_set.add_argument('name')
    plan_remove=plan_sub.add_parser('remove',help='Remove a manually configured plan label.')
    plan_remove.add_argument('--harness',choices=('claude','antigravity'),required=True)
    plan_sub.add_parser('show',help='Show configured plan labels and plan prices.')
    price=plan_sub.add_parser('price',help='Your monthly plan price in USD, so usage can show list-price value versus what the plan costs (kept locally; no provider account data is read).').add_subparsers(dest='price_action',required=True)
    price_set=price.add_parser('set',help='Set the monthly price you pay for a plan.')
    price_set.add_argument('--harness',choices=('claude','codex'),required=True)
    price_set.add_argument('usd',type=float,help='Monthly price in USD, for example 100.')
    credits=plan_sub.add_parser('credits',help='A credits balance you read in the vendor\'s app, kept with the date you entered it (never updated by tokenatlas: credits are drawn only after the plan\'s included usage, which logs do not show).').add_subparsers(dest='credits_action',required=True)
    credits_set=credits.add_parser('set',help='Record the balance you see now.')
    credits_set.add_argument('--harness',choices=('codex',),required=True)
    credits_set.add_argument('balance',type=float)
    credits_remove=credits.add_parser('remove',help='Forget the recorded balance.')
    credits_remove.add_argument('--harness',choices=('codex',),required=True)
    price_remove=price.add_parser('remove',help='Remove a plan price.')
    price_remove.add_argument('--harness',choices=('claude','codex'),required=True)
    profile=commands.add_parser('profile',help='Configure report-only local provider labels.')
    profile_sub=profile.add_subparsers(dest='profile_action',required=True)
    provider=profile_sub.add_parser('provider',help='Manage local provider names.')
    provider_sub=provider.add_subparsers(dest='provider_action',required=True)
    provider_add=provider_sub.add_parser('add',help='Add a local provider name.')
    provider_add.add_argument('name')
    provider_remove=provider_sub.add_parser('remove',help='Remove a local provider name.')
    provider_remove.add_argument('name')
    provider_sub.add_parser('show',help='Show configured local provider names.')
    proj_alias=profile_sub.add_parser('project-alias',help='Map a renamed or old project path/id to a target project.')
    proj_alias_sub=proj_alias.add_subparsers(dest='project_alias_action',required=True)
    proj_alias_add=proj_alias_sub.add_parser('add',help='Map an old project path/id to a target project.')
    proj_alias_add.add_argument('source')
    proj_alias_add.add_argument('target')
    proj_alias_remove=proj_alias_sub.add_parser('remove',help='Remove a project alias.')
    proj_alias_remove.add_argument('source')
    proj_alias_sub.add_parser('show',help='Show configured project aliases.')


def _build_parser():
    from tokenatlas import sessions, view
    parser=Parser(prog='tokenatlas',description='Local observed token history. Analytics are offline; only the explicit upgrade command contacts PyPI.')
    parser.add_argument('--version',action='version',version=f'%(prog)s {__version__}')
    parser.add_argument('--db',type=Path,help='History database; default $XDG_STATE_HOME/tokenatlas/history.sqlite3.')
    commands=parser.add_subparsers(dest='command',required=True)
    view.add_parser(commands)
    refresh=commands.add_parser('refresh',help='Import changed files; preserve retained observations.')
    which=refresh.add_mutually_exclusive_group(required=True)
    which.add_argument('--harness',choices=harnesses.NAMES,help='Harness to import; required unless --all is given.')
    which.add_argument('--all',action='store_true',help='Refresh every harness from its default roots; missing ones are reported as absent.')
    refresh.add_argument('--root',type=Path,help='Override the harness session directory (with --harness); default the harness configured root.')
    refresh.add_argument('--cloud',action='store_true',help='With --all: also pull cloud-session usage after the refresh (sync-cloud). An unreachable service is reported, never fatal.')
    commands.add_parser('sync-cloud',help='Pull cloud-session usage from the ingest service (TOKENATLAS_CLOUD_URL, TOKENATLAS_CLOUD_READ_TOKEN) and import it as a cloud root.')
    opener=commands.add_parser('open',help='Refresh, build the report (private by default) and open it in the browser.')
    opener.add_argument('--html',type=Path,help=f'Report path; default: report.html next to the database ({_state_base()/"tokenatlas"/"report.html"}).')  # no migration side effect
    opener.add_argument('--shared',action='store_true',help='Pseudonymize the report instead of keeping project labels.')
    opener.add_argument('--lang',choices=('auto','sv','en'),default='auto',help='Report language; auto uses the saved view language, then the browser (Swedish for sv, otherwise English).')
    opener.add_argument('--no-browser',action='store_true',help='Print only the report path instead of launching a browser (also TOKENATLAS_NO_BROWSER=1). Omit --json for a plain path; --json returns a structured receipt instead.')
    opener.add_argument('--no-refresh',action='store_true',help='Use the saved history as it is.')
    shower=commands.add_parser('show',help='Open the latest report in the browser at once: no refresh, no rebuild (tokenatlas open refreshes it).')
    shower.add_argument('--html',type=Path,help=f'Report path; default: report.html next to the database ({_state_base()/"tokenatlas"/"report.html"}).')
    shower.add_argument('--print-path',action='store_true',help='Print only the existing report path without launching a browser (also TOKENATLAS_NO_BROWSER=1). Omit --json for a plain path; --json returns a structured receipt instead.')
    snapshot=commands.add_parser('snapshot',help='Write a consistent private copy of the history database.')
    snapshot.add_argument('out',type=Path)
    importer=commands.add_parser('import',help="Merge another machine's snapshot into this database.")
    importer.add_argument('snapshot',type=Path)
    importer.add_argument('--label',required=True,help='Name for the source machine, e.g. pi:huginmunin.local.')
    berget_importer=commands.add_parser('import-emissions',help='Attach sanitized Berget usage.emissions JSONL to matching saved requests.')
    berget_importer.add_argument('path',type=Path,help='JSONL with harness, request_id, model, timestamp and usage.emissions.')
    calculator=commands.add_parser('calculate-emissions',help='Calculate Berget-compatible emissions offline from explicit model, hardware, grid and request inputs.')
    calculator.add_argument('path',type=Path,help='JSON file with explicit model, hardware, grid and request objects.')
    _add_report_parser(commands)
    for name,text in (('session','Show the session tree, per-model totals and outcomes for one root session.'),
                      ('rate','List threads of a session, list top-N unrated turns (--top), or record an outcome rating for a unit.')):
        sub=commands.add_parser(name,help=text)
        if name=='session':
            sub.add_argument('id',help='Root session id, or harness:id when ambiguous.')
        else:
            sub.add_argument('id',nargs='?',help='Root session id, or harness:id when ambiguous (omit with --top).')
        sub.add_argument('--outcomes',type=Path,help='Outcomes JSONL; default outcomes.jsonl next to the database.')
        sub.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
        if name=='session':
            sub.add_argument('--json',action='store_true')
            sub.add_argument('--no-infer',action='store_true',help='Do not link headless children by time and cwd.')
        else:
            sub.add_argument('--top',nargs='?',const=10,type=int,default=None,help='List the top N costliest unrated turns with copy-ready rate commands (default: 10).')
            sub.add_argument('--json',action='store_true')
            sub.add_argument('--unit');sub.add_argument('--thread',action='append',default=[])
            sub.add_argument('--outcome',choices=sessions.OUTCOMES);sub.add_argument('--note',default='')
    rated_cmd=commands.add_parser('outcomes',help='Cost per outcome: what rated work cost across all sessions (pass/partial/redo/wrong), the share that was redo or wrong, and how much of the cost is rated at all.')
    rated_cmd.add_argument('--days',type=int,help='Only the last N days (default: all history).')
    rated_cmd.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses UTC.')
    rated_cmd.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses UTC.')
    rated_cmd.add_argument('--outcomes',type=Path,help='Outcomes JSONL; default outcomes.jsonl next to the database.')
    rated_cmd.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    rated_cmd.add_argument('--json',action='store_true')
    act_cmd=commands.add_parser('actions',help='Next actions: copy-ready experiments tied to your cost facts (investigations, not verdicts; no model call, no savings estimate).')
    hybrid_cmd=commands.add_parser('hybrid',help='Hybrid L1 + local delegation net savings: avoided cloud cost (at reference model rates) minus actual L1 orchestration/review overhead.')
    hybrid_cmd.add_argument('--days',type=int,help='Only the last N days (default: all history).')
    hybrid_cmd.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses the command timezone (UTC).')
    hybrid_cmd.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses the command timezone (UTC).')
    hybrid_cmd.add_argument('--project',help='Filter to one project id or label.')
    hybrid_cmd.add_argument('--ref-model',help='Reference cloud model for avoided cost (default: claude-sonnet-4-5).')
    hybrid_cmd.add_argument('--pad-minutes',type=int,default=30,help='Minutes before/after local session to pair L1 cloud overhead in the same project (default: 30).')
    hybrid_cmd.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    hybrid_cmd.add_argument('--json',action='store_true')
    act_cmd.add_argument('--days',type=int,help='Only the last N days (default: all history).')
    act_cmd.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses UTC.')
    act_cmd.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses UTC.')
    act_cmd.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    act_cmd.add_argument('--json',action='store_true')
    top=commands.add_parser('top',help='Rank the most expensive turns: an initiating input plus everything it caused, including follow-up inputs and subagent work.')
    top.add_argument('-n','--limit',type=int,default=10)
    top.add_argument('--by',choices=('cost','tokens'),default='cost')
    top.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    top.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    top.add_argument('--harness',choices=harnesses.NAMES)
    top.add_argument('--project',help='A project: its id, a saved directory or its label (worktrees and subdirectories roll up to their repository).')
    top.add_argument('--provider',help='Canonical provider filter (applies provider_aliases).')
    top.add_argument('--plan',help='Canonical subscription plan label to include (case-insensitive; use unknown for missing metadata).')
    top.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    top.add_argument('--json',action='store_true')
    top.add_argument('--keep-text',action='store_true',help='Store the text and context of the current global top -n turns in top-prompts.json next to the history (0600).')
    top.add_argument('--forget-text',action='store_true',help='Delete the stored prompt text.')
    top.add_argument('--with-text',action='store_true',help='With --json: include stored text and turn context.')
    top.add_argument('--titles',action='store_true',help='Also read each listed turn\'s title from your local logs (falling back to its first genuine user prompt). Printed only, never stored; cloud sessions have none.')
    usage=commands.add_parser('usage',help='One glance: plan meters with reset times, the token mix (input/output/cache) and tokens and list price by harness and model, for a date range.')
    usage.add_argument('--days',type=int,help='Only the last N days (default 7).')
    usage.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses --timezone.')
    usage.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses --timezone.')
    usage.add_argument('--window',choices=('5h','7d'),help='Also show, per harness, what ran inside the current vendor window (reset time minus its length, until now).')
    usage.add_argument('--threads',type=int,default=10,help='How many threads to list (largest first).')
    usage.add_argument('--titles',action='store_true',help='Also read each listed thread\'s title and what it made (pull requests, commits, edits) from your local logs. Printed only, never stored; cloud sessions have none.')
    usage.add_argument('--by',choices=('day','week'),help='Also show the token mix and list price per local day or week, per harness (a trend; --json has the models too).')
    usage.add_argument('--activity',action='store_true',help='Also include tool, MCP/plugin, skill, and lines-of-code activity read from local logs.')
    usage.add_argument('--history',action='store_true',help='Also include historical 5-hour and weekly plan usage windows.')
    usage.add_argument('--messages',action='store_true',help='Also include user turns and requests over time by model and surface.')
    usage.add_argument('--harness',choices=harnesses.NAMES)
    usage.add_argument('--project',help='A project: its id, a saved directory or its label.')
    usage.add_argument('--provider',help='Canonical provider filter (applies provider_aliases).')
    usage.add_argument('--timezone',help='IANA timezone for dates and reset times (default: this machine\'s).')
    usage.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    activity_cmd=commands.add_parser('activity',help='Tool, MCP/plugin, skill, and observed lines-of-code activity across harnesses (read from local logs; never stores source code or prompts).')
    activity_cmd.add_argument('--days',type=int,help='Only the last N days (default: all history unless --start/--end is given).')
    activity_cmd.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses --timezone.')
    activity_cmd.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses --timezone.')
    activity_cmd.add_argument('--by',choices=('day','week'),default='day',help='Bucket size for activity over time (day or week; default day).')
    activity_cmd.add_argument('--harness',choices=harnesses.NAMES)
    activity_cmd.add_argument('--project',help='A project: its id, a saved directory or its label.')
    activity_cmd.add_argument('--provider',help='Canonical provider filter (applies provider_aliases).')
    activity_cmd.add_argument('--max-turns',type=int,default=200,help='Maximum number of largest turns (by tokens) to inspect from local logs (default 200).')
    activity_cmd.add_argument('--timezone',help='IANA timezone for buckets and dates without offsets (default: this machine\'s).')
    activity_cmd.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    cache=commands.add_parser('cache',help='Explain cache spend: full re-caches by cause (idle gap, model switch, ...), the resume tax per session and a 5-minute versus 1-hour TTL what-if (Claude; list-price estimates).')
    cache.add_argument('--days',type=int,help='Only the last N days (default: all history).')
    cache.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses the command timezone (UTC).')
    cache.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses the command timezone (UTC).')
    cache.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    cache.add_argument('--json',action='store_true')
    cache.add_argument('--min-write',type=int,default=5000,help='Smallest cache write (tokens) counted as a full re-cache (default 5000).')
    cache.add_argument('--share',type=float,default=0.5,help='Smallest share of a request input that is cache write to count as a full re-cache, 0-1 (default 0.5).')
    cache.add_argument('--top',type=int,default=10,help='Sessions listed in the resume-tax ranking (default 10).')
    cache.add_argument('--private',action='store_true',help='Name the project of each ranked session; by default only the session id prefix is shown.')
    facts=commands.add_parser('insights',help='Cost facts: deterministic list-price statements computed from the saved observations (no language model, no interpretation).')
    facts.add_argument('--days',type=int,help='Only the last N days (default: all history).')
    facts.add_argument('--start',help='Inclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    facts.add_argument('--end',help='Exclusive ISO 8601 date/time; no offset uses the command timezone (UTC for top/insights).')
    facts.add_argument('--prices',type=Path,help='Price table JSON; default the packaged price table.')
    facts.add_argument('--json',action='store_true')
    facts.add_argument('--timezone',default='UTC',help='Timezone label for token-efficiency evidence (ISO boundaries retain their explicit offsets).')
    facts.add_argument('--top-projects',type=int,default=20,help='Number of projects listed by cost (0 = all).')
    facts.add_argument('--private',action='store_true',help='Name projects and their directories; by default projects are pseudonyms (Project 001, ...) without paths.')
    facts.add_argument('--top-turns',type=int,default=50,help='Number of linked work turns in token-concentration facts (1–10000).')
    facts.add_argument('--context-threshold',type=int,default=200000,help='Input-token threshold for context-volume facts; a presentation choice, not a waste detector.')
    facts.add_argument('--scenario-population',choices=('large_context_input','subagent_input'),help='Opt-in hypothetical input-reduction population; requires --reduction-percent.')
    facts.add_argument('--reduction-percent',type=float,help='Hypothetical input reduction, 0–100; no prediction of savings.')
    overhead=commands.add_parser('overhead',help='Fixed context overhead: floor tokens, instruction and skill sizes (needs a prior overhead --refresh).',
                                 description='Fixed context overhead: floor tokens, instruction and skill sizes. Reads overhead rows stored in the history database; '
                                             'request history from refresh/collect does not include them, and only --refresh scans the harness session logs and writes them. '
                                             'An empty result carries a reason and reason_code explaining why.')
    overhead.add_argument('--refresh',action='store_true',help='Scan the default harness session roots and store overhead rows before reporting (slow on large histories).')
    overhead.add_argument('--harness',choices=harnesses.NAMES)
    overhead.add_argument('--since',help='Inclusive ISO timestamp of the session start, e.g. 2026-10-11T00:00:00+02:00 or 2026-10-11T00:00:00Z; a timestamp without an offset is read as UTC.')
    overhead.add_argument('--json',action='store_true')
    collect=commands.add_parser('collect',help='One scheduled run under a lock: refresh, top text if opted in, report, remote sync, report again.')
    collect.add_argument('--remote',action='append',default=[],metavar='TAG:HOST',help='Remote machine to sync (repeatable); else REMOTE_HOSTS_OVERRIDE or the remote-hosts file in the state directory.')
    collect.add_argument('--remote-sync',type=Path,help='Remote sync script; default the packaged one, or $TOKENATLAS_REMOTE_SYNC.')
    collect.add_argument('--sync-timeout',type=int,default=600,help='Seconds for the whole remote sync before its process group is killed (default 600).')
    collect.add_argument('--no-report',action='store_true',help='Do not build the report.')
    collect.add_argument('--cloud',action='store_true',default=None,help='Also pull cloud-session usage (sync-cloud). Enabled automatically when cloud env vars are set.')
    collect.add_argument('--no-cloud',dest='cloud',action='store_false',help='Skip cloud-session pull even when cloud env vars are set.')
    collect.add_argument('--lang',choices=('auto','sv','en'),default='auto',help='Report language.')
    schedule=commands.add_parser('schedule',help='Install, inspect or remove the platform scheduler for collect.')
    schedule.add_argument('--every',default='30m',metavar='DURATION',help='Run interval, for example 30m, 1h or 1d (default 30m).')
    schedule.add_argument('--remote',action='append',default=[],metavar='TAG:HOST',help='Remote machine to sync (repeatable).')
    schedule.add_argument('--dry-run',action='store_true',help='Print exact scheduler files and commands without writing or executing them.')
    schedule_action=schedule.add_mutually_exclusive_group()
    schedule_action.add_argument('--status',action='store_true',help='Show the installed TokenAtlas schedule and last log run.')
    schedule_action.add_argument('--remove',action='store_true',help='Remove only scheduler entries owned by TokenAtlas.')
    upgrade=commands.add_parser('upgrade',help='Check PyPI or upgrade TokenAtlas in a supported isolated installation.')
    upgrade_action=upgrade.add_mutually_exclusive_group()
    upgrade_action.add_argument('--check',action='store_true',help='Check the latest PyPI version without installing it.')
    upgrade_action.add_argument('--version',metavar='VERSION',help='Install this exact version; an older version is allowed for rollback.')
    upgrade.add_argument('--yes',action='store_true',help='Proceed without an interactive confirmation (required for automation).')
    status=commands.add_parser('statusline',help='Claude Code statusline: one line from the stdin payload and the totals cache refresh writes (no network); --setup prints the settings snippet; quota readings are recorded by default (--no-record-quota or TOKENATLAS_NO_QUOTA=1 turns it off).')
    status.add_argument('--setup',action='store_true')
    status.add_argument('--record-quota',action='store_true')
    status.add_argument('--no-record-quota',action='store_true')
    _add_quota_parsers(commands)
    _add_plan_profile_parsers(commands)
    doctor=commands.add_parser('doctor',help='Show source availability, import errors and known coverage limits.')
    doctor.add_argument('--prices',type=Path,help='Override the price table used for coverage diagnostics.')
    doctor.add_argument('--codex-forks',action='store_true',help='Also scan local Codex rollouts for forks still booked under their parent (before TOKEN-221). Read-only; reads every rollout, so it is slow.')
    parser.set_defaults(json=False)
    configure_json(parser)
    return parser


def _cmd_plan(args, parser, data):
    if args.plan_action=='price':
        if args.price_action=='set':
            if not usage_profiles.valid_price(args.usd):
                parser.exit(2, 'usage: plan price must be above 0 and at most 100000 USD per month\n')
            data.setdefault('plan_prices',{})[args.harness]=args.usd
        else:data.setdefault('plan_prices',{}).pop(args.harness,None)
        return usage_profiles.save(args.db,data)
    if args.plan_action=='credits':
        if args.credits_action=='set':
            if not usage_profiles.valid_balance(args.balance):
                parser.exit(2, 'usage: credits balance must be between 0 and 10000000\n')
            data.setdefault('credits',{})[args.harness]=dict(balance=args.balance,entered_at=datetime.now(ZoneInfo('UTC')).isoformat(timespec='seconds'))
        else:data.setdefault('credits',{}).pop(args.harness,None)
        return usage_profiles.save(args.db,data)
    if args.plan_action=='set':
        if not usage_profiles._valid_name(args.name):
            parser.exit(2, 'usage: plan name must be 1–120 printable characters\n')
        data.setdefault('plans',{})[args.harness]=args.name
        return usage_profiles.save(args.db,data)
    if args.plan_action=='remove':
        data.get('plans',{}).pop(args.harness,None)
        return usage_profiles.save(args.db,data)
    return data


def _cmd_profile(args, parser, data):
    if args.profile_action=='provider':
        if args.provider_action=='add':
            if not usage_profiles._valid_name(args.name):
                parser.exit(2, 'usage: provider name must be 1–120 printable characters\n')
            data.setdefault('local_providers',[]).append(args.name)
            return usage_profiles.save(args.db,data)
        if args.provider_action=='remove':
            data['local_providers']=[x for x in data.get('local_providers',[]) if x.lower()!=args.name.strip().lower()]
            return usage_profiles.save(args.db,data)
    elif args.profile_action=='project-alias':
        if args.project_alias_action=='add':
            src=usage_profiles._valid_project_ref(args.source)
            dst=usage_profiles._valid_project_ref(args.target)
            if not src or not dst or src==dst:
                parser.exit(2, 'usage: source and target must be distinct non-empty names (1–512 chars)\n')
            data.setdefault('project_aliases',{})[src]=dst
            return usage_profiles.save(args.db,data)
        if args.project_alias_action=='remove':
            data.get('project_aliases',{}).pop(args.source.strip(),None)
            return usage_profiles.save(args.db,data)
    return data


def _validate_days(args):
    if args.days is not None and (args.days<1 or args.start or args.end):
        raise ValueError('--days must be at least 1 and cannot be combined with --start or --end')


def _validate_insights_args(args):
    _validate_days(args)
    ZoneInfo(args.timezone)
    if not 1<=args.top_turns<=10000:raise ValueError('--top-turns must be between 1 and 10000')
    if args.context_threshold<1:raise ValueError('--context-threshold must be positive')
    if (args.scenario_population is None)!=(args.reduction_percent is None):raise ValueError('--scenario-population and --reduction-percent must be supplied together')
    if args.reduction_percent is not None and not 0<=args.reduction_percent<=100:raise ValueError('--reduction-percent must be finite and between 0 and 100')


def _validate_cache_args(args):
    _validate_days(args)
    if args.min_write<1:raise ValueError('--min-write must be at least 1')
    if not 0<=args.share<=1:raise ValueError('--share must be between 0 and 1')
    if args.top<1:raise ValueError('--top must be at least 1')


def _validate_refresh_args(args):
    if args.all and args.root:raise ValueError('--root cannot be used with --all')
    if args.cloud and not args.all:raise ValueError('--cloud needs --all')


def _validate_top_args(args):
    if args.limit<1:raise ValueError('--limit must be at least 1')
    if args.keep_text and args.forget_text:raise ValueError('--keep-text and --forget-text cannot be combined')


def _validate_usage_activity_args(args):
    _validate_days(args)
    if args.command=='activity' and args.max_turns<1:raise ValueError('--max-turns must be at least 1')
    if args.timezone:ZoneInfo(args.timezone)


def _validate_quota_args(args):
    if args.quota!='history':return
    if args.days is not None and args.days<1:raise ValueError('--days must be at least 1')
    if args.timezone:ZoneInfo(args.timezone)


_ARG_VALIDATORS={
    'refresh':_validate_refresh_args,
    'top':_validate_top_args,
    'insights':_validate_insights_args,
    'outcomes':_validate_days,
    'actions':_validate_days,
    'hybrid':_validate_days,
    'cache':_validate_cache_args,
    'usage':_validate_usage_activity_args,
    'activity':_validate_usage_activity_args,
    'quota':_validate_quota_args,
}


def _validate_command_args(args):
    validator=_ARG_VALIDATORS.get(args.command)
    if validator:validator(args)


def _parse_window_bound(args, name):
    value=getattr(args,name)
    if not value:return None
    tz_arg=getattr(args,'timezone',None)
    if not tz_arg:
        tz=__import__('tokenatlas.usage',fromlist=['x']).local_zone() or _LocalZone if args.command in ('usage','activity') else 'UTC'
    else:tz=tz_arg
    return iso_date(value,name,tz)


def _resolve_report_options(args):
    max_age=parse_duration(args.max_age) if args.max_age is not None else None
    if (args.if_changed or max_age is not None) and not args.html:raise ValueError('--if-changed and --max-age need --html')
    ZoneInfo(args.timezone)
    if args.html:_output_path(args.html,args.db)
    return max_age


def _resolve_window_args(args):
    if args.command not in ('report','top','insights','cache','outcomes','actions','usage','activity','hybrid'):
        return None,None,None
    max_age=_resolve_report_options(args) if args.command=='report' else None
    start,end=_parse_window_bound(args,'start'),_parse_window_bound(args,'end')
    if start and end and start>=end:raise ValueError('--start must precede --end')
    if args.command not in ('report','top') and (args.days or (args.command=='usage' and not start and not end)):
        end=datetime.now(ZoneInfo('UTC'));start=end-timedelta(days=args.days or 7)
    return start,end,max_age


def _cmd_calculate_emissions(args):
    from dataclasses import fields
    from tokenatlas.berget_calculator import (ModelInputs, HardwareInputs, GridInputs,
                                               RequestInputs, calculate_emissions)
    raw=args.path.expanduser().read_bytes()
    if len(raw)>1048576:raise ValueError('calculator input exceeds 1 MiB')
    payload=json.loads(raw)
    if not isinstance(payload,dict) or set(payload)!={'model','hardware','grid','request'}:
        raise ValueError('calculator input needs exactly model, hardware, grid and request objects')
    values={}
    for name,cls in (('model',ModelInputs),('hardware',HardwareInputs),
                     ('grid',GridInputs),('request',RequestInputs)):
        entry=payload[name]
        if not isinstance(entry,dict) or set(entry)!={field.name for field in fields(cls)}:
            raise ValueError(f'calculator {name} needs every documented field and no extras')
        values[name]=cls(**entry)
    emit('calculate-emissions',{'usage':{'emissions':calculate_emissions(**values)}})
    return 0


def _validate_quota_snapshot_args(args):
    if args.bucket and args.harness!='antigravity':
        raise ValueError('--bucket is only valid with --harness antigravity')
    if args.plan and args.harness!='codex':
        raise ValueError('--plan is only valid with --harness codex')
    if args.pct_5h is not None and args.rem_5h is not None:
        raise ValueError('pass either --5h or --remaining-5h, not both')
    if args.pct_7d is not None and args.rem_7d is not None:
        raise ValueError('pass either --7d or --remaining-7d, not both')
    if all(v is None for v in (args.pct_5h,args.rem_5h,args.pct_7d,args.rem_7d)):
        raise ValueError('provide at least one of --5h, --7d, --remaining-5h, or --remaining-7d')


def _build_quota_limits_payload(args, budget_mod):
    limits_payload={}
    for key,label,raw_pct,raw_rem,raw_reset in (
        ('five_hour','5h',args.pct_5h,args.rem_5h,args.resets_5h),
        ('seven_day','7d',args.pct_7d,args.rem_7d,args.resets_7d),
    ):
        if raw_pct is None and raw_rem is None:
            if raw_reset is not None:raise ValueError(f'--resets-{label} requires --{label} or --remaining-{label}')
            continue
        pct=round(100.0-round(budget_mod.parse_used(raw_rem,allow_zero=True)*100.0,6),6) if raw_rem is not None else round(budget_mod.parse_used(raw_pct,allow_zero=True)*100.0,6)
        entry={'used_percentage':pct}
        if raw_reset is not None:
            entry['resets_at']=budget_mod.parse_time(raw_reset,'--resets-'+label).timestamp()
        limits_payload[key]=entry
    return limits_payload


def _cmd_quota_snapshot(args):
    from tokenatlas import budget as _budget
    _validate_quota_snapshot_args(args)
    now=_budget.parse_time(args.at,'--at') if args.at else datetime.now(timezone.utc)
    payload={'rate_limits':_build_quota_limits_payload(args,_budget)}
    if args.session:payload['session_id']=args.session
    db_path=args.db.expanduser()
    if args.harness=='claude':
        recorded=statusline.record_quota(payload,db_path,now)
        out={'harness':'claude','recorded':recorded,'path':str(statusline.quota_path(db_path)),'rate_limits':statusline.quota_values(payload)}
    else:
        account=args.bucket if args.harness=='antigravity' else None
        plan_type=(args.plan.strip().lower() if args.plan and args.plan.strip() else None) if args.harness=='codex' else None
        recorded=statusline.record_snapshot(args.harness,payload,db_path,now,account=account,plan_type=plan_type)
        out={'harness':args.harness,'account':account,'plan_type':plan_type,'recorded':recorded,'path':str(statusline.snapshot_path(db_path)),'rate_limits':statusline.quota_values(payload)}
    if args.json:emit('quota',out)
    else:print(f"{'recorded' if recorded else 'unchanged'}: {out['path']}")
    return 0


def _cmd_quota_history(args, done):
    from tokenatlas import pricing, prompts, quota_history as _quota_history, usage as _usage
    from tokenatlas.history import History
    if not args.db.expanduser().is_file():raise NotFound('history database does not exist; run refresh first')
    with History(args.db,read_only=True) as history:
        history.connection.execute('BEGIN')
        table=shared.call(pricing.load_prices,args.prices)
        with progress.step('Read history'):everything,events=_plan_history(history)
        assigned=shared.call(prompts.assign_prompts,everything)
        owner={id(r):a for r,a in zip(everything,assigned)}
        scope=_select_records(everything,None,None,args.harness,None)
        scope_assigned=[owner[id(r)] for r in scope]
        scope_events=[e for e in events if args.harness in (None,e.get('harness'))]
        claude=_claude_quota(args.db) if args.harness in (None,'claude') else None
        zone=ZoneInfo(args.timezone) if args.timezone else _usage.local_zone()
        now=datetime.now(ZoneInfo('UTC'))
        cutoff=now-timedelta(days=args.days) if args.days is not None else None
        with progress.step('Quota window history'):
            result=_quota_history.build_window_history(scope,scope_events,table=table,assigned=scope_assigned,claude_sidecar=claude,tz=zone,memo={},now=now,since=cutoff)
            if args.titles:
                _quota_history.enrich_titles(result,everything,assigned,local=history.local_source_paths())
    done()
    if args.json:emit('quota_history',result)
    else:print('\n'.join(_quota_history.render_window_history_text(result,zone)).lstrip('\n'))
    return 0


def _cmd_quota_show_with_history(args, done):
    from tokenatlas import budget, insights, pricing, prompts, quota_share
    from tokenatlas.history import History
    with History(args.db,read_only=True) as history:  # the automatic budgets are computed from the history (#116); read-only so it neither migrates the schema nor opens a write transaction (TOKEN-203)
        history.connection.execute('BEGIN')
        cache={}
        claude_path=_claude_quota(args.db)
        table_cached=pricing.load_prices()
        now_utc=datetime.now(timezone.utc)
        snap_tok=quota_share.claude_token(claude_path) if claude_path else None
        manual_path=budget.path_for(args.db)
        manual_tok=quota_share.claude_token(manual_path) if manual_path.is_file() else None
        auto_key=(budget.CACHE_VERSION,str(history.path),history.revision,history.revision_token,snap_tok,manual_tok,budget.table_id(table_cached),args.keep,now_utc.strftime('%Y-%m-%dT%H'))
        auto_cpath=budget.cache_path_for(args.db)
        try:
            if not auto_cpath.is_symlink() and (auto_cpath.resolve()==Path(args.db).expanduser().resolve() or (auto_cpath.exists() and os.path.samefile(auto_cpath,Path(args.db).expanduser()))):auto_cpath=None  # never write the cache over the database (TOKEN-308)
        except (OSError,RuntimeError):pass  # an unusable optional cache path (a symlink loop): the cache helpers ignore it
        cached_auto=budget.load_auto_cache(auto_cpath,auto_key) if auto_cpath else None
        def cached_records():
            if 'records' not in cache:
                with progress.step('Read history'):cache['records'],cache['events']=_plan_history(history)
            return cache['records']
        def window_records():
            # A Claude `--used` comparison with nothing to reprice (budget.window_read_is_enough, decided by budget.run on the readings it will reprice) is answered from
            # its own window; the other cases need older rows (plan, repricing, meter) and read the whole history (TOKEN-308, TOKEN-309). Claude cost needs neither the
            # limit events nor the plan annotation, so only the rows are read.
            if 'records' in cache:return cache['records']
            try:
                span=timedelta(minutes=budget.window_minutes(args.window))
                end_dt=budget.parse_time(args.at,'--at') if getattr(args,'at',None) else now_utc
                if getattr(args,'resets',None):
                    r_dt=budget.parse_time(args.resets,'--resets')
                    lo,hi=r_dt-span-timedelta(minutes=5),max(end_dt,r_dt)+timedelta(minutes=5)
                else:lo,hi=end_dt-span-timedelta(minutes=5),end_dt+timedelta(minutes=5)
            except (ValueError,OverflowError):return cached_records()  # bad or extreme input: the full read gives the same message or answer as the first run
            with progress.step('Read window'):
                cache['records']=history.records(start=lo,end=hi,harness=args.harness);cache['events']=[]
            return cache['records']
        def automatic(keep):
            if cached_auto is not None and keep==args.keep:
                return cached_auto[0],cached_auto[1]
            cached_records()
            with progress.step('Automatic budgets'):
                cache['table']=table_cached
                records,table=cache['records'],cache['table']
                if 'assigned' not in cache:cache['assigned']=prompts.assign_prompts(records)
                assigned=cache['assigned']
                if 'hits' not in cache:cache['hits']=_hits(history,records,cache['events'],assigned=assigned)
                if 'snapshots' not in cache:cache['snapshots']=quota_share.snapshots_from_records(records,assigned=assigned,events=cache['events'],claude=claude_path)
                hits,snapshots=cache['hits'],cache['snapshots']
                desktop=quota_share.read_claude_desktop(claude_path)
                computed=budget.auto_budgets(records,hits,snapshots,table,keep,now_utc,desktop_readings=desktop)
                cache['computed_auto']=computed
                return computed
        def over_cap(auto,manual):
            if cached_auto is not None:
                return cached_auto[2]
            with progress.step('Check budget caps'):
                if 'records' not in cache:
                    with progress.step('Read history'):cache['records'],cache['events']=_plan_history(history)
                records=cache['records'];table=cache.get('table',table_cached)
                if 'assigned' not in cache:cache['assigned']=prompts.assign_prompts(records)
                assigned=cache['assigned']
                memo={};cost_of=insights.memo_cost(table,memo)
                shares=quota_share.compute(records,table,cost_of=cost_of,assigned=assigned,events=cache['events'],claude=claude_path)[1]
                unfit=budget.over_cap(auto,manual,records,table,{k for k,v in shares.items() if v['label'] in ('observed','estimate','range')})
                if 'computed_auto' in cache and auto_cpath:
                    budget.save_auto_cache(auto_cpath,auto_key,cache['computed_auto'][0],cache['computed_auto'][1],unfit)
                return unfit
        def vendor_meter(reading):
            from tokenatlas import quota_status
            if reading['harness'] not in ('codex', 'antigravity'):
                return None
            recs = cached_records()
            evs = cache.get('events') or ()
            extra_snaps = _quota_snapshots(args.db)
            rows = quota_status.collect(recs, evs, claude=None, now=now_utc, extra_snapshots=extra_snaps)
            return budget.latest_vendor_meter(
                rows,
                reading['harness'],
                reading['minutes'],
                plan=reading.get('plan'),
                bucket=reading.get('bucket'),
                now=now_utc,
            )
        return budget.run(args,args.db,cached_records,lambda:table_cached,_printing(done),automatic,over_cap,vendor_meter_fn=vendor_meter,window_records_fn=window_records) or 0


def _cmd_quota(args, done):
    if args.quota=='snapshot':return _cmd_quota_snapshot(args)
    if args.quota=='history':return _cmd_quota_history(args, done)
    from tokenatlas import budget, pricing
    from tokenatlas.history import History
    if args.quota!='calibrate':
        if args.quota=='show' and args.db.expanduser().is_file():
            return _cmd_quota_show_with_history(args, done)
        return budget.run(args,args.db,None,pricing.load_prices,_printing(done)) or 0
    if not args.db.expanduser().is_file():raise NotFound('history database does not exist; run refresh first')
    with History(args.db) as history:
        history.connection.execute('BEGIN')
        return budget.run(args,args.db,lambda:_plan_history(history)[0],pricing.load_prices,_printing(done)) or 0


def _cmd_activity(args, history, start, end, done):
    from tokenatlas import activity as _activity, pricing, prompts, usage as _usage
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    aliases=table.get('provider_aliases') or {}
    with progress.step('Read history'):everything,_events=_plan_history(history)
    args.project=_project_arg(history,args.project)
    selected=_select_records(everything,start,end,args.harness,args.project,provider=args.provider,provider_aliases=aliases)
    if not selected:raise NoData()
    assigned=shared.call(prompts.assign_prompts,everything)
    owner={id(r):a for r,a in zip(everything,assigned)}
    selected_assigned=[owner[id(r)] for r in selected]
    local=frozenset(history.local_source_paths())
    zone=ZoneInfo(args.timezone) if args.timezone else _usage.local_zone()
    with progress.step('Activity'):
        result=_activity.build_activity(selected,selected_assigned,table,local=local,universe=(everything,assigned),by=args.by,tz=zone,max_turns=args.max_turns,memo={})
    done()
    if args.json:emit('activity',result)
    else:print('\n'.join(_activity.render_activity_text(result)))
    return 0


def _render_usage_output(args, result, zone, now):
    from tokenatlas import usage as _usage
    if args.json:emit('usage',result);return 0
    text=_usage.render_text(result,ZoneInfo(args.timezone) if args.timezone else None)
    extra=(_usage.render_trend(result['trend']) if result.get('trend') else [])
    if result.get('messages'):extra+=_usage.render_messages_text(result['messages'])
    if result.get('activity'):
        from tokenatlas import activity as _activity
        extra+=['',*_activity.render_activity_text(result['activity'])]
    if result.get('quota_history'):
        from tokenatlas import quota_history as _quota_history
        extra+=_quota_history.render_window_history_text(result['quota_history'],zone)
    extra+=(_usage.render_plan_value(result['plan_value']) if result.get('plan_value') else [])+_usage.render_credits(result.get('credits'),now,zone,args.harness)
    print(text+('\n'+'\n'.join(extra) if extra else ''))
    return 0


def _collect_usage_meters(args, everything, events, assigned, now):
    from tokenatlas import quota_share, quota_status, subscriptions
    claude=_claude_quota(args.db)
    extra_snaps=_quota_snapshots(args.db)
    snaps=quota_share.snapshots_from_records(everything,assigned=assigned,events=events,claude=claude)
    rows=[r for r in quota_status.collect(everything,events,claude=claude,now=now,snapshots=snaps,extra_snapshots=extra_snaps) if args.harness in (None,r['harness'])]
    configured=usage_profiles.load(args.db).get('plans') or {}
    for r in rows:  # a meter without an observed plan falls back to the configured one (TOKEN-250)
        manual=subscriptions.canonical_plan(configured.get(r['harness'])) if r['harness'] in subscriptions.MANUAL_PLAN_HARNESSES else None
        r['plan_source']='observed' if r.get('plan_type') else ('manual' if manual else 'n/a' if r['harness'] in subscriptions.NO_PLAN_HARNESSES else 'none')
        if r['plan_source']=='manual':r['plan_type']=manual
    return claude,rows


def _attach_usage_plan_value(args, result, everything, table, zone, start, end, now, memo):
    from tokenatlas import usage as _usage
    profile=usage_profiles.load(args.db)
    if profile.get('credits'):result['credits']=profile['credits']
    prices=profile.get('plan_prices') or {}
    if prices:
        lo=start.astimezone(zone) if start else None;hi=((end or now)-timedelta(microseconds=1)).astimezone(zone)
        result['plan_value']=_usage.plan_value(_select_records(everything,None,None,args.harness,None),table,prices,zone,end,now,memo,(f'{lo.year:04d}-{lo.month:02d}' if lo else '0000-00',f'{hi.year:04d}-{hi.month:02d}'))


def _attach_usage_extras(args, result, everything, selected, events, assigned, assign, table, claude, local, zone, start, end, now, memo):
    from tokenatlas import usage as _usage
    if args.by:result['trend']=_usage.trend(selected,table,args.by,zone,memo,start,end,now)
    bucket=args.by or 'day'
    if args.messages:
        with progress.step('Messages over time'):
            result['messages']=_usage.messages_trend(selected,assign(selected),table,by=bucket,tz=zone,memo=memo,start=start,end=end,now=now)
    if args.activity:
        from tokenatlas import activity as _activity
        with progress.step('Activity'):
            result['activity']=_activity.build_activity(selected,assign(selected),table,local=local,universe=(everything,assigned),by=bucket,tz=zone,max_turns=200,memo=memo)
    if args.history:
        from tokenatlas import quota_history as _quota_history
        with progress.step('Quota window history'):
            hist_scope=_select_records(everything,None,None,args.harness,None)
            hist_events=[e for e in events if args.harness in (None,e.get('harness'))]
            result['quota_history']=_quota_history.build_window_history(hist_scope,hist_events,table=table,assigned=assign(hist_scope),claude_sidecar=claude if args.harness in (None,'claude') else None,tz=zone,memo=memo,now=now)
    _attach_usage_plan_value(args,result,everything,table,zone,start,end,now,memo)


def _cmd_usage(args, history, start, end, done):
    from tokenatlas import pricing, prompts, usage as _usage
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    aliases=table.get('provider_aliases') or {}
    with progress.step('Read history'):everything,events=_plan_history(history)
    args.project=_project_arg(history,args.project)
    selected=_select_records(everything,start,end,args.harness,args.project,provider=args.provider,provider_aliases=aliases)
    now=datetime.now(ZoneInfo('UTC'))
    with progress.step('Plan meters'):
        assigned=shared.call(prompts.assign_prompts,everything)
        claude,rows=_collect_usage_meters(args,everything,events,assigned,now)
    zone=ZoneInfo(args.timezone) if args.timezone else _usage.local_zone()
    first_event,last_event=_scope_bounds(everything,args.harness,args.project,args.provider,aliases)
    if not selected and (args.provider or not rows):raise _no_data(first_event,last_event,zone,scope={'harness':args.harness,'project':args.project,'provider':args.provider})
    local=frozenset(history.local_source_paths()) if (args.titles or args.activity) else frozenset()
    titles_memo={};owner={id(r):a for r,a in zip(everything,assigned)};assign=lambda rs:[owner[id(r)] for r in rs]
    with progress.step('Usage'):
        memo={};result=_usage.build(selected,table,rows,start,end,now,memo,assign(selected),max(1,args.threads),quota_events=events,harness=args.harness)
        result['window'].update(timezone=window_mod.tz_label(zone),default_range=not(args.days or args.start or args.end),first_event=first_event,last_event=last_event)
        if args.titles:
            with progress.step('Thread titles and outcomes'):_usage.enrich_threads(result['threads'],selected,assign(selected),local,universe=(everything,assigned),memo=titles_memo)
        if args.window:
            scope=_select_records(everything,None,None,args.harness,args.project,provider=args.provider,provider_aliases=aliases)
            enrich_fn=(lambda view,rs:_usage.enrich_threads(view,rs,assign(rs),local,universe=(everything,assigned),memo=titles_memo)) if args.titles else None
            result['windows'],result['windows_skipped']=_usage.scoped_windows(scope,rows,table,args.window,now,assign,memo,max(1,args.threads),{r['harness'] for r in scope},enrich_fn,quota_events=events)
    _attach_usage_extras(args,result,everything,selected,events,assigned,assign,table,claude,local,zone,start,end,now,memo)
    done()
    return _render_usage_output(args, result, zone, now)


def _cmd_cache(args, history, start, end, done):
    from tokenatlas import cache_spend, pricing
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    with progress.step('Read history'):everything,_events=_plan_history(history)
    with progress.step('Cache spend'):result=cache_spend.analyze(everything,table,start,end,min_write=args.min_write,share=args.share,top=args.top,private=args.private)
    done()
    if not result['applicable']['requests'] and not result['applicable']['not_applicable_requests_with_cache_writes'] and not (result.get('implicit_cache') or {}).get('applicable', {}).get('requests'):raise NoData()
    if args.json:emit('cache',result)
    else:print(cache_spend.render_text(result))
    return 0


def _cmd_hybrid(args, history, start, end, done):
    from tokenatlas import hybrid as _hybrid, pricing, usage_profiles
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    profile=usage_profiles.load(args.db)
    with progress.step('Read history'):everything,_events=_plan_history(history)
    project=_project_arg(history,getattr(args,'project',None))
    with progress.step('Hybrid net savings'):
        result=_hybrid.build(
            everything, table, start=start, end=end,
            project=project,
            ref_model=getattr(args,'ref_model',None),
            pad_minutes=getattr(args,'pad_minutes',_hybrid.DEFAULT_PAD_MINUTES),
            extra_local_providers=profile.get('local_providers'),
        )
    done()
    if args.json:emit('hybrid',result)
    else:print(_hybrid.render_text(result))
    return 0


def _cmd_actions(args, history, start, end, done):
    from tokenatlas import actions as _actions, insights, pricing
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    with progress.step('Read history'):everything,_events=_plan_history(history)
    with progress.step('Cost facts'):facts=insights.cost_facts(everything,table,start,end)
    built=_actions.with_text(_actions.build(facts))
    done()
    if args.json:emit('actions',built)
    else:print(_actions.render_text(built))
    return 0


def _cmd_outcomes(args, history, start, end, done):
    from tokenatlas import outcomes as _outcomes, sessions
    history.connection.execute('BEGIN')
    price,_retrieved=sessions.default_pricer(args.prices)
    with progress.step('Read history'):records=history.records()
    path=args.outcomes or Path(args.db).with_name('outcomes.jsonl')
    with progress.step('Cost per outcome'):result=_outcomes.summarize(records,price,sessions.load_outcomes(path,None),start,end)
    done()
    if args.json:emit('outcomes',result)
    else:print(_outcomes.render_text(result))
    return 0


def _cmd_rate_output(args, result, path):
    from tokenatlas import sessions
    if not args.unit:
        threads=[n for n in sessions.iter_nodes(result['root']) if n is not result['root']]
        if args.json:
            emit('rate',{'root_session':result['root']['id'],'threads':[dict(key=sessions.thread_key(n),models=n['models'],tokens=sessions._tokens(n),cost=n['cost']) for n in threads]})
            return 0
        if not threads:
            print('no rateable threads: the root thread is coordination, not a unit of work',file=sys.stderr)
        for node in threads:
            print(f"{sessions.thread_key(node)}  {', '.join(node['models']) or '-'}  {sessions._tokens(node)}"
                  f"  {sessions._money(node['cost'],node['cost_coverage'],node['lower_bound'])}")
        return 0
    keys={sessions.thread_key(n) for n in sessions.iter_nodes(result['root']) if n is not result['root']}
    for key in args.thread:
        if key not in keys:raise NotFound(f'unknown thread {key!r}; run rate {args.id} to list threads')
    line={'v':1,'root_session':result['root']['id'],'unit':args.unit,
          'threads':[sessions._thread_of_key(k) for k in args.thread],'outcome':args.outcome,
          'note':args.note,'ts':datetime.now(ZoneInfo('UTC')).strftime('%Y-%m-%dT%H:%M:%SZ')}
    sessions.append_outcome(path,line)
    emit('rate',line)
    return 0


def _cmd_rate_top(args, history, done):
    from tokenatlas import pricing, prompts, sessions
    limit=args.top
    if limit is None or limit<1:
        raise ValueError('--top must be >= 1')
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices)
    with progress.step('Read history'):records,_events=_plan_history(history)
    path=args.outcomes or Path(args.db).with_name('outcomes.jsonl')
    rated_items=sessions.load_outcomes(path,None)
    rated_roots=set()
    for item in rated_items:
        rs=item.get('root_session')
        if isinstance(rs,str) and rs:
            rated_roots.add(rs);rated_roots.add(rs.partition(':')[2] or rs)
    rated_threads={t.get('session') for item in rated_items for t in (item.get('threads') or ()) if isinstance(t,dict) and t.get('session')}
    with progress.step('Rank unrated turns'):
        ranked=prompts.top_prompts(records,table,k=max(limit*3,30))
    candidates=[]
    for row in ranked.get('prompts',()):
        sess=row.get('session')
        harness=row.get('harness')
        if not sess or sess in rated_roots or sess in rated_threads:
            continue
        cmd=f"tokenatlas rate {sess}"
        candidates.append({
            'session':sess,'harness':harness,'project_label':row.get('project_label'),
            'turn_id':row.get('turn_id'),'cost_usd':row.get('cost'),'requests':row.get('requests'),
            'command':cmd,
        })
        if len(candidates)>=limit:
            break
    done()
    if args.json:
        emit('rate',{'mode':'top','limit':limit,'candidates':candidates})
        return 0
    if not candidates:
        print('No unrated turns found.')
        return 0
    print(f'Top {len(candidates)} costliest unrated turns (run `tokenatlas rate <id>` to list rateable threads):')
    for idx,c in enumerate(candidates,1):
        cost=f"${c['cost_usd']:,.2f}" if c['cost_usd'] is not None else 'unpriced'
        print(f"  {idx:>2}. {cost:>9}  {c['harness'] or '-'}  {c['project_label'] or '-'}  ({c['requests']} reqs)")
        print(f"      {c['command']}")
    return 0


def _cmd_session_or_rate(args, history, done):
    from tokenatlas import sessions
    if args.command=='rate' and getattr(args,'top',None) is not None:
        return _cmd_rate_top(args, history, done)
    history.connection.execute('BEGIN')
    price,retrieved=sessions.default_pricer(args.prices)
    with progress.step('Read history'):records=history.records()
    with progress.step('Build session tree'):result=sessions.build_tree(records,args.id,infer=not getattr(args,'no_infer',False),price=price)
    done()
    path=args.outcomes or Path(args.db).with_name('outcomes.jsonl')
    if args.command=='session':
        rated=sessions.load_outcomes(path,args.id)
        eff=sessions.efficiency(result,rated) if rated else None
        if args.json:
            result['efficiency']=eff;result['prices_retrieved']=retrieved
            emit(args.command,result)
        else:print(sessions.render(result,eff,retrieved))
        return 0
    return _cmd_rate_output(args, result, path)


def _open_report_state(args, history, path):
    from tokenatlas import view
    from tokenatlas.report import coverage_key, report_state
    source_status=history.doctor()
    profile=_usage_profile(args.db)
    spec=_spec('redacted' if args.shared else 'local',DEFAULT_TIMEZONE,'day',{},args.lang)
    spec['usage_profile']=profile
    saved_view=view.load(args.db)
    spec['view']=view.for_report(saved_view,redact=args.shared)
    budget_token=_budget_token(args.db)
    if budget_token:spec['budget_token']=budget_token
    if not args.shared:spec['dest']=str(path.absolute())  # a private report names its file: a moved copy is rebuilt, never reused
    store_token=None if args.shared else _store_token(args.db)
    state=report_state(history.revision,history.machine,spec,coverage_key(source_status,redact=args.shared),history.revision_token,store_token,datetime.now(ZoneInfo('UTC')).date().isoformat(),_quota_token(args.db))
    return source_status,profile,saved_view,state


def _cmd_open(args, history, path, done):
    from tokenatlas import pricing, prompts, sessions
    from tokenatlas.report import build_report, read_report_state, render_report, write_report
    path=_output_path(path,args.db)  # the database may have just been created under a case alias
    if not args.no_refresh:
        summary=refresh_all(history)
        print('refresh: '+', '.join(f"{e['harness']} {e['status']}" for e in summary['harnesses']),file=sys.stderr)
    history.connection.execute('BEGIN')
    with progress.step('Check saved report'):
        source_status,profile,saved_view,state=_open_report_state(args,history,path)
    if path.exists() and read_report_state(path)==state:
        result={'html':str(path.resolve()),'skipped':True,'reason':'unchanged'}
    else:
        with progress.step('Read history'):records,events=_plan_history(history)
        assigned=prompts.assign_prompts(records);table=pricing.load_prices()
        texts,ctx=_visible(history,args.db,records,assigned=assigned,table=table) if not args.shared else (None,None)
        budgets=_budgets(args.db,table,lambda:records)
        with progress.step('Limit hits'):hits_all=_hits(history,records,events,assigned)
        local_sources=frozenset(history.local_source_paths()) if not args.shared else None
        payload=build_report(records,source_status,DEFAULT_TIMEZONE,redact=args.shared,prompt_texts=texts,table=table,lang=args.lang,prompt_context=ctx,prompt_inputs=None if args.shared else _counts(ctx),limit_hits=hits_all,all_hits=hits_all,quota_events=events,claude_quota=_claude_quota(args.db),quota_snapshots=_quota_snapshots(args.db),budgets=budgets,assigned=assigned,whole_assigned=assigned,profile=profile,view=saved_view,local_sources=local_sources,include_activity=True,activity_max_turns=120,outcome_items=sessions.load_outcomes(args.db.with_name('outcomes.jsonl'),None))
        payload['initial_granularity']='day'
        if not args.shared:payload.update(saved_at=str(path.absolute()),reopen=_reopen(path,args.db,always=True))
        with progress.step('Render and write report'):write_report(path,render_report(payload,state=state))
        result={'html':str(path.resolve()),'observations':len(records),'privacy':payload['privacy']}
    no_browser=args.no_browser or os.environ.get('TOKENATLAS_NO_BROWSER')=='1'
    if not no_browser:
        with progress.step('Open browser'):_open_in_browser(path)
    done()
    if no_browser and not args.json:print(path.absolute());return 0,None
    print(f'Report: {path.absolute()} (reopen any time with: {_reopen(path,args.db,always=True)})',file=sys.stderr)
    return None,result


def _multi_root_refresh(history, harness, roots_fn, fallback):
    found=[r for r in roots_fn() if _present(r)]
    return _refresh_roots(history,harness,found or [fallback])


def _refresh_single_harness(args, history, roots):
    from tokenatlas import why
    if args.root or args.harness!='claude':
        with progress.step(f'Refresh {args.harness}') as shown:
            if not args.root and args.harness in ('codex','antigravity'):
                fn=why.codex_roots if args.harness=='codex' else why.antigravity_roots
                result=_multi_root_refresh(history,args.harness,fn,roots[args.harness])
            else:result=history.refresh(args.harness,args.root or roots[args.harness])
            shown.failed=result['status']!='ok'
        return result
    cowork,problems=why.cowork_scan()
    with progress.step('Refresh claude') as shown:
        results=[history.refresh('claude',root) for root in [roots['claude'],*cowork]]
        result=_with_problems(results[0] if len(results)==1 else aggregate(results),problems);shown.failed=result['status']!='ok'
    return result


def _cmd_refresh(args, history):
    from tokenatlas import why
    if args.all:
        result=refresh_all(history)
        if args.cloud:
            from tokenatlas.cloud_sync import CloudSyncError
            try:result['cloud']=_sync_cloud(history,args.db)
            except CloudSyncError as exc:result['cloud']={'status':'error','error':str(exc)}
        return result
    roots={h:why.harness_root(h)[0] for h in harnesses.NAMES}
    result=_refresh_single_harness(args,history,roots)
    with progress.step('Record project roots'):history.update_project_roots()
    with progress.step('Update statusline cache'):statusline.refresh_cache(history)
    return result


def _merge_one_live_context(shown, key, c, titles):
    if key not in shown:
        entry={'inputs':{'count':(c.get('inputs') or {}).get('count')},'activity':c.get('activity'),'outcomes':c.get('outcomes')}
        title=c.get('title') or (c.get('inputs') or {}).get('first') if titles else None
        if title:entry['title']=title
        shown[key]=entry
    elif titles and not shown[key].get('title'):
        title=c.get('title') or (shown[key].get('inputs') or {}).get('first') or (c.get('inputs') or {}).get('first')
        if title:shown[key]={**shown[key],'title':title}


def _merge_top_live_context(ctx, live, titles):
    shown={k:v for k,v in ctx.items() if v}
    for key,c in live.items():_merge_one_live_context(shown,key,c,titles)
    return shown


def _attach_one_top_json(p, texts, ctx, live, with_text, titles):
    key=(p['harness'],p['session'],p['turn_id']);c=ctx.get(key)
    source='stored' if c else 'logs' if key in live else None
    c=c or live.get(key) or {};a=c.get('activity') or {}
    p['inputs']=(c.get('inputs') or {}).get('count')
    p['activity']={k:a.get(k) for k in ('shell','edits','web','subagents')};p['context_source']=source
    if with_text or titles:
        title=c.get('title')
        p['title']=title or ((c.get('inputs') or {}).get('first') if titles else None)
    if with_text:
        p['final']=c.get('final') if source=='stored' else None
        p['text']=texts.get(key);p['context']=ctx.get(key)


def _attach_top_json_fields(args, result, texts, ctx, live):
    for p in result['prompts']:_attach_one_top_json(p,texts,ctx,live,args.with_text,args.titles)


def _apply_top_quota_and_budgets(args, history, result, everything, selected, events, assigned, table, start, end, filtered, aliases):
    from tokenatlas import budget, insights, limits, quota_share
    with progress.step('Limit hits'):hits=shared.call(limits.limit_hits,everything,events,table,assigned=assigned)
    all_hits=hits
    if filtered:hits=limits.scope_hits(hits,selected,args.harness,start,end,args.project,provider=args.provider,universe=everything,assigned=assigned,provider_aliases=aliases)
    limits.mark_turns(result['prompts'],hits)
    memo={};cost_of=insights.memo_cost(table,memo)
    with progress.step('Quota shares'):snaps,shares=quota_share.compute(everything,table,cost_of=cost_of,only={(p['harness'],p['session'],p['turn_id']) for p in result['prompts']},events=events,claude=_claude_quota(args.db),assigned=assigned)
    quota_share.mark_turns(result['prompts'],shares)
    derived=budget.load_derived(budget.path_for(args.db),table=table,records_fn=lambda:everything)
    if any((p.get('quota_share') or {}).get('label') not in ('observed','estimate','range') for p in result['prompts']):
        derived=budget.combine(derived,_auto_budgets(history,args.db,table,everything,all_hits,snaps or None,events=events)[0])
    if derived:
        budget.mark_turns(result['prompts'],derived,budget.turn_costs(everything,assigned,cost_of,table))


def _finalize_top_output(args, history, result, everything, assigned, texts, ctx, kept, start, end, first_event, last_event, done):
    from tokenatlas import prompt_store
    if kept:result['text_store']=kept
    done()
    live=prompt_store.live_contexts(result['prompts'],everything,history.machine,history.local_source_paths(),assigned=assigned)
    shown=_merge_top_live_context(ctx, live, args.titles)
    result['window']=window={'start':start.isoformat() if start else None,'end':end.isoformat() if end else None,'by':args.by,'range_timezone':'UTC','display_timezone':DEFAULT_TIMEZONE,'first_event':first_event,'last_event':last_event}
    if not args.json:
        print(render_top(result,texts,shown,window))
        if kept:print(f"kept text for {kept['kept']+kept['added']} prompts in {kept['path']} ({kept['added']} new, {kept['evicted']} evicted)",file=sys.stderr)
        return 0,None
    _attach_top_json_fields(args, result, texts, ctx, live)
    return None,result


def _cmd_top(args, history, start, end, done):
    from tokenatlas import budget, pricing, prompt_store, prompts
    history.connection.execute('BEGIN')
    store=prompt_store.store_path(args.db)
    if args.forget_text:
        prompt_store.forget(store);done();emit('top',{'forgotten':str(store)});return 0,None
    table=shared.call(pricing.load_prices,args.prices);aliases=table.get('provider_aliases') or {}
    with progress.step('Read history'):everything,events=_plan_history(history)
    assigned=shared.call(prompts.assign_prompts,everything)
    args.project=_project_arg(history,args.project)
    filtered=any(x is not None for x in (start,end,args.harness,args.project,args.provider,args.plan))
    selected=_select_records(everything,start,end,args.harness,args.project,provider=args.provider,provider_aliases=aliases) if filtered else everything
    if args.plan is not None:selected=[r for r in selected if r.get('plan')==args.plan]
    keep={prompts.ident(r) for r in selected} if filtered else None
    with progress.step('Rank turns'):
        global_ranked=shared.call(prompts.top_prompts,everything,table,args.limit,args.by,assigned=assigned)
        result=global_ranked if not filtered else prompts.top_prompts(everything,table,args.limit,args.by,keep,assigned=assigned)
    kept=prompt_store.update(store,everything,table,history.machine,args.limit,args.by,local=history.local_source_paths(),ranked=global_ranked,assigned=assigned,revision=history.revision,history_token=history.revision_token,prices=budget.table_id(table)) if args.keep_text else None
    first_event,last_event=_scope_bounds(everything,args.harness,args.project,args.provider,aliases)
    if not selected:raise _no_data(first_event,last_event,ZoneInfo('UTC'),scope={'harness':args.harness,'project':args.project,'provider':args.provider})
    _apply_top_quota_and_budgets(args,history,result,everything,selected,events,assigned,table,start,end,filtered,aliases)
    texts,ctx=prompt_store.visible_all(store,everything,table,ranked=global_ranked,ranked_choice=(args.limit,args.by))
    return _finalize_top_output(args,history,result,everything,assigned,texts,ctx,kept,start,end,first_event,last_event,done)


def _render_insights_text(args, result, end):
    from tokenatlas import insights
    print(insights.render_text(result))
    if result['projects']:
        print('\nProjects by list price (worktrees and subdirectories roll up to their repository)')
        for p in result['projects']:
            cost='n/a' if p['cost'] is None else ('' if p['cost_complete'] else '≥')+f"${p['cost']:,.2f}"
            print(f"  {terminal_safe(str(p['label']))}: {cost}; {p['requests']:,} requests; {p['directory_count']} director{'y' if p['directory_count']==1 else 'ies'}")
    print(_render_plan_facts(result['subscriptions']))
    evidence=result['token_efficiency']
    print('\nToken efficiency (known tokens; not a measure of waste)')
    note='' if end else ' (end = latest collection or request, not the time of this command)'
    print(f"  Window: {evidence['window']['start']} to {evidence['window']['end']} ({args.timezone}){note}; snapshot {evidence['window']['snapshot']}")
    for fact in evidence['facts']:
        print(f"  {fact['id']}: {fact['numerator']:,} / {fact['denominator']:,} tokens; complete={fact['complete']}")
    if evidence.get('scenario'):print('  Hypothetical input reduction (overlapping populations; not predicted savings): '+str(evidence['scenario']['hypothetical_reduction']))
    print('  Use --json for formulas, coverage and bounded pseudonymous contributors.')


def _insights_efficiency_bounds(history, everything, start, end, now):
    from tokenatlas import prompts
    imports=[json.loads(row[0]) for row in history.connection.execute('SELECT data FROM imports')]
    observed=[prompts._t(value) for entry in imports for key in ('last_attempt','last_success') if (value:=entry.get(key))]
    observed.extend(prompts._t(r['ts']) for r in everything)
    snapshot=max((stamp for stamp in observed if stamp<=now),default=datetime(1970,1,1,tzinfo=ZoneInfo('UTC')))
    efficiency_end=end or snapshot+timedelta(milliseconds=1)
    efficiency_start=start or min((prompts._t(r['ts']) for r in everything),default=efficiency_end-timedelta(days=30))
    if efficiency_start>=efficiency_end:
        if start is not None:efficiency_end=efficiency_start+timedelta(milliseconds=1)
        else:efficiency_start=efficiency_end-timedelta(days=30)
    return efficiency_start,efficiency_end,snapshot


def _cmd_insights(args, history, start, end, done):
    from tokenatlas import efficiency, insights, limits, outcomes as outcomes_mod, pricing, projects, prompts, quota_share, sessions, subscriptions
    now=datetime.now(ZoneInfo('UTC'))
    history.connection.execute('BEGIN')
    table=shared.call(pricing.load_prices,args.prices);memo={}
    with progress.step('Read history'):everything,events=_plan_history(history)
    assigned=shared.call(prompts.assign_prompts,everything)
    with progress.step('Limit hits'):hits=shared.call(limits.limit_hits,everything,events,table,assigned=assigned)
    with progress.step('Quota shares'):shares=quota_share.turn_shares(everything,quota_share.snapshots_from_records(everything,assigned=assigned,events=events,claude=_claude_quota(args.db)),table,insights.memo_cost(table,memo))
    with progress.step('Cost facts'):result=insights.cost_facts(everything,table,start,end,hits=hits,quota=shares,memo=memo)
    with progress.step('Cost per outcome'):
        rated=sessions.load_outcomes(args.db.with_name('outcomes.jsonl'),None)
        if rated:insights.add_outcomes(result,outcomes_mod.summarize(everything,lambda obs:pricing.price_observation(obs,table),rated,start,end))
    selected_indices=[i for i,r in enumerate(everything) if (start is None or prompts._t(r['ts'])>=start) and (end is None or prompts._t(r['ts'])<end)]
    selected=[everything[i] for i in selected_indices]
    result['projects']=projects.summary(selected,insights.memo_cost(table,memo),limit=args.top_projects,redact=not args.private)
    first_event,last_event=window_mod.event_bounds(everything)
    if not selected:raise _no_data(first_event,last_event,ZoneInfo(args.timezone))
    result['window'].update(timezone=args.timezone,first_event=first_event,last_event=last_event)
    result['subscriptions']=subscriptions.plan_facts(selected,table,assigned=[assigned[i] for i in selected_indices],no_plan_bucket=True)
    efficiency_start,efficiency_end,snapshot=_insights_efficiency_bounds(history,everything,start,end,now)
    with progress.step('Token-efficiency facts'):
        result['token_efficiency']=efficiency.facts(
            efficiency.rows_from_records(everything,timezone=args.timezone,assigned=assigned),
            start=efficiency_start.isoformat(),end=efficiency_end.isoformat(),snapshot=snapshot.isoformat(),
            timezone=args.timezone,top_n=args.top_turns,context_threshold=args.context_threshold)
        if args.scenario_population:
            result['token_efficiency']['scenario']=efficiency.scenario(result['token_efficiency'],args.scenario_population,args.reduction_percent)
    done()
    if not args.json:_render_insights_text(args, result, end);return 0,None
    return None,result


def _cmd_doctor(args, history):
    from tokenatlas import pricing, why
    forks=None
    if args.codex_forks:  # before the read transaction: a slow scan must not pin a snapshot
        try:
            with progress.step('Scan Codex forks'):forks=history.codex_fork_report()
        except (sqlite3.Error,OSError) as exc:forks={'error':f'{type(exc).__name__}: {exc}'}
    history.connection.execute('BEGIN')
    result=history.doctor()
    if forks is not None:result['codex_forks']=forks
    now = datetime.now(timezone.utc)
    recent=history.records(start=now - timedelta(days=30), end=now)
    result['pricing']=pricing.diagnostics(recent,pricing.load_prices(args.prices), now=now)
    quota=_quota_status(args.db)
    since=datetime.fromisoformat(quota['last_snapshot']) if quota.get('last_snapshot') else now-timedelta(days=30)  # independent of the pricing horizon above
    result['claude_quota']=_quota_silence(quota,history.records(start=min(since,now-timedelta(days=1)),end=now,harness='claude'),history.machine)
    result['roots']={h:dict(zip(('path','source'),(str(r),src))) for h in harnesses.NAMES for r,src in [why.harness_root(h)]}
    result['roots']['antigravity']['paths']=[str(r) for r in why.antigravity_roots()]  # every Antigravity surface (App, CLI, IDE) that refresh reads
    return result


def _check_report_html_skip(args, history, source_status, max_age):
    from tokenatlas import view
    from tokenatlas.report import coverage_key, read_report_state, report_state
    with progress.step('Check saved report'):
        path=_output_path(args.html,args.db)
        profile=_usage_profile(args.db)
        spec=_spec('local' if args.private else 'redacted',args.timezone,args.granularity,vars(args),args.lang)
        spec['usage_profile']=profile
        saved_view=view.load(args.db)
        spec['view']=view.for_report(saved_view,redact=not args.private)
        budget_token=_budget_token(args.db)
        if budget_token:spec['budget_token']=budget_token
        if args.private:spec['dest']=str(path.absolute())
        if args.no_activity:spec['no_activity']=True
        store_token=None if not args.private else _store_token(args.db)
        state=report_state(history.revision,history.machine,spec,coverage_key(source_status,redact=not args.private),history.revision_token,store_token,datetime.now(ZoneInfo('UTC')).date().isoformat(),_quota_token(args.db))
    reason=None
    if path.exists() and (args.if_changed or max_age is not None):
        found=read_report_state(path);age=time.time()-path.stat().st_mtime
        if args.if_changed and found==state:reason='unchanged'
        elif max_age is not None and found is not None and found[0]==state[0] and 0<=age<max_age:reason='too recent'
    return path,profile,saved_view,state,reason


def _filter_non_html_records(records, project, provider, provider_aliases, filters):
    want_provider=provider_aliases.get(provider,provider) if provider is not None else None
    extra={k:v for k,v in filters.items() if k!='provider' and v is not None}
    return [row for row in records
            if (project is None or row.get('project_id')==project)
            and (want_provider is None or provider_aliases.get(row.get('provider'),row.get('provider'))==want_provider)
            and all(row.get(key)==value for key,value in extra.items())]


def _load_report_records(args, history, start, end):
    from tokenatlas import pricing
    table=shared.call(pricing.load_prices,None)
    provider_aliases=table.get('provider_aliases') or {}
    filters={key:getattr(args,key) for key in ('model','effort','provider','agent')}
    if args.html or args.project is not None:
        universe,events=_plan_history(history)
        args.project=_project_arg(history,args.project)
        narrowed=any(x is not None for x in (start,end,args.harness,args.project,args.session,args.turn,*filters.values()))
        records=_select_records(universe,start,end,args.harness,args.project,args.session,args.turn,provider_aliases=provider_aliases,**filters) if narrowed else universe
        return table,provider_aliases,records,(universe if args.html else records),events
    records=_resolved(history,history.records(start,end,args.harness,None,args.session,args.turn))
    args.project=_project_arg(history,args.project)
    records=_filter_non_html_records(records,args.project,args.provider,provider_aliases,filters)
    return table,provider_aliases,records,records,[]


def _write_report_html(args, history, records, universe, events, assigned, whole_assigned, hits_all, scoped, filtered, source_status, table, profile, saved_view, path, state, done):
    from tokenatlas import sessions
    from tokenatlas.report import build_report, render_report, write_report
    texts,ctx=_visible(history,args.db,universe,assigned=whole_assigned,table=table) if args.private else (None,None)
    budgets=_budgets(args.db,table,lambda:universe)
    include_activity=not args.no_activity
    local_sources=frozenset(history.local_source_paths()) if (args.private and include_activity) else None
    payload=build_report(records,source_status,args.timezone,redact=not args.private,prompt_texts=texts,table=table,lang=args.lang,prompt_context=ctx,prompt_inputs=_counts(ctx) if args.private else None,limit_hits=scoped,universe=universe if filtered else None,all_hits=hits_all,quota_events=events,claude_quota=_claude_quota(args.db),quota_snapshots=_quota_snapshots(args.db),budgets=budgets,assigned=assigned,whole_assigned=whole_assigned,profile=profile,view=saved_view,local_sources=local_sources,include_activity=include_activity,activity_max_turns=120,outcome_items=sessions.load_outcomes(args.db.with_name('outcomes.jsonl'),None))
    payload['initial_granularity']=args.granularity
    if args.private:payload.update(saved_at=str(path.absolute()),reopen=_reopen(path,args.db))
    with progress.step('Render and write report'):write_report(path,render_report(payload,state=state))
    done()
    print(f'Report: {path.absolute()}',file=sys.stderr)
    return {'html':str(path.resolve()),'observations':len(records),'privacy':payload['privacy'],'billing_verified':False,'coverage_complete':False}


def _cmd_report(args, history, start, end, max_age, done):
    from tokenatlas import limits, prompts
    from tokenatlas.history import summarize
    history.connection.execute('BEGIN')
    source_status=history.doctor()
    path=profile=saved_view=state=None
    if args.html:
        path,profile,saved_view,state,reason=_check_report_html_skip(args,history,source_status,max_age)
        if reason:
            done();emit('report',{'html':str(path.resolve()),'skipped':True,'reason':reason})
            print(f'Report: {path.absolute()} (unchanged)',file=sys.stderr);return 0,None
    with progress.step('Read history'):
        table,provider_aliases,records,universe,events=_load_report_records(args,history,start,end)
    scoped=hits_all=assigned=whole_assigned=None;filtered=False
    if args.html:
        filtered=any(getattr(args,key) is not None for key in ('start','end','harness','project','session','turn','model','effort','provider','agent'))
        assigned=shared.call(prompts.assign_prompts,records) if not filtered else prompts.assign_prompts(records)
        whole_assigned=shared.call(prompts.assign_prompts,universe) if filtered else assigned
        with progress.step('Limit hits'):hits_all=_hits(history,universe,events,whole_assigned)
        scoped=limits.scope_hits(hits_all,records,args.harness,start,end,args.project,args.session,args.turn,args.model,args.effort,args.provider,args.agent,universe,assigned=whole_assigned,provider_aliases=provider_aliases)
    if not records and any(getattr(args,key) is not None for key in FILTERS) and (not args.html or not scoped):raise NoData()
    if args.html:
        return None,_write_report_html(args,history,records,universe,events,assigned,whole_assigned,hits_all,scoped,filtered,source_status,table,profile,saved_view,path,state,done)
    with progress.step('Summarize'):result=summarize(records,args.granularity,args.timezone,provider_aliases=provider_aliases)
    result['window']={'start':args.start,'end':args.end}
    result['source_status']=dict(source_status,cloud=cloud_sync.without_ids(source_status.get('cloud')),imports=cloud_sync.redact_imports(source_status.get('imports')))
    if args.records:result['records']=records
    return None,result


def _check_refresh_status(args, result):
    entries=result.get('harnesses',result.get('roots',[result]))
    sources=[source for entry in entries for source in entry.get('roots',[entry])]
    missing=[source for source in sources if source.get('status')=='missing']
    only_absent=missing and all(source.get('root') and not _present(source['root']) for source in missing)
    status=3 if result.get('status')=='missing' and only_absent and all(source.get('status') in ('ok','absent','missing') for source in sources) else 1
    exc=CLIError('Some sources could not be refreshed.',status,'Inspect source statuses; run tokenatlas doctor --json.')
    exc.details=result
    if args.json:raise exc
    emit(args.command,result)
    return error(args.command,exc,False)


def _cmd_snapshot(args, history):
    with progress.step('Write snapshot'):return None, history.snapshot(args.out)


def _cmd_import(args, history):
    with progress.step('Import snapshot'):result=history.import_snapshot(args.snapshot,args.label)
    if result.get('warning'):print(f"usage: warning: {terminal_safe(result['warning'])}",file=sys.stderr)
    return None, result


def _cmd_import_emissions(args, history):
    from tokenatlas.berget_import import import_emissions
    with progress.step('Import Berget emissions'):return None, import_emissions(history,args.path)


_HISTORY_DISPATCH={
    'activity':lambda a,h,s,e,m,o,d:(_cmd_activity(a,h,s,e,d),None),
    'usage':lambda a,h,s,e,m,o,d:(_cmd_usage(a,h,s,e,d),None),
    'cache':lambda a,h,s,e,m,o,d:(_cmd_cache(a,h,s,e,d),None),
    'actions':lambda a,h,s,e,m,o,d:(_cmd_actions(a,h,s,e,d),None),
    'hybrid':lambda a,h,s,e,m,o,d:(_cmd_hybrid(a,h,s,e,d),None),
    'outcomes':lambda a,h,s,e,m,o,d:(_cmd_outcomes(a,h,s,e,d),None),
    'session':lambda a,h,s,e,m,o,d:(_cmd_session_or_rate(a,h,d),None),
    'rate':lambda a,h,s,e,m,o,d:(_cmd_session_or_rate(a,h,d),None),
    'open':lambda a,h,s,e,m,o,d:_cmd_open(a,h,o,d),
    'sync-cloud':lambda a,h,s,e,m,o,d:(None,_sync_cloud(h,a.db)),
    'refresh':lambda a,h,s,e,m,o,d:(None,_cmd_refresh(a,h)),
    'top':lambda a,h,s,e,m,o,d:_cmd_top(a,h,s,e,d),
    'insights':lambda a,h,s,e,m,o,d:_cmd_insights(a,h,s,e,d),
    'snapshot':lambda a,h,s,e,m,o,d:_cmd_snapshot(a,h),
    'import':lambda a,h,s,e,m,o,d:_cmd_import(a,h),
    'import-emissions':lambda a,h,s,e,m,o,d:_cmd_import_emissions(a,h),
    'doctor':lambda a,h,s,e,m,o,d:(None,_cmd_doctor(a,h)),
    'report':lambda a,h,s,e,m,o,d:_cmd_report(a,h,s,e,m,d),
}


def _dispatch_with_history(args, history, start, end, max_age, open_path, done):
    handler=_HISTORY_DISPATCH.get(args.command,_HISTORY_DISPATCH['report'])
    return handler(args,history,start,end,max_age,open_path,done)


def _run_early_command(args, parser):
    from tokenatlas import view
    if args.command=='upgrade':
        if args.db is not None:parser.error('--db cannot be used with upgrade')
        from tokenatlas import upgrade as _upgrade
        return _upgrade.run(args)
    if args.command=='schedule':
        from tokenatlas import schedule as _schedule
        return _schedule.run(args)
    if args.command=='show':
        return _show(Path(args.html or (args.db.expanduser().parent if args.db else _state_base()/'tokenatlas')/'report.html').expanduser(),args.print_path,args.json)
    if args.db is None:args.db=default_db()
    if args.command=='view':return view.run(args)
    if args.command in ('plan','profile'):
        data=usage_profiles.load(args.db)
        data=_cmd_plan(args,parser,data) if args.command=='plan' else _cmd_profile(args,parser,data)
        emit(args.command,data);return 0
    return None


def _run_standalone_command(args, done):
    if args.command=='collect':
        from tokenatlas import collect as _collect
        return _collect.run(args)
    if args.command=='calculate-emissions':return _cmd_calculate_emissions(args)
    if args.command=='overhead':
        from tokenatlas import overhead as _overhead
        return _overhead.run(args)
    if args.command=='quota':return _cmd_quota(args, done)
    return None


def _is_read_only_command(args):
    if args.command in ('report','insights','cache','outcomes','actions','usage','activity','session','doctor','hybrid'):return True
    if args.command=='rate' and getattr(args,'top',None) is not None:return True
    if args.command=='top' and not args.keep_text and not args.forget_text:return True
    return args.command=='quota' and args.quota in ('show','history')


def _check_history_preconditions(args):
    if args.command not in ('refresh','import','open','sync-cloud') and not args.db.expanduser().is_file():
        raise NotFound('history database does not exist; run refresh first')
    if args.command=='rate':
        if getattr(args,'top',None) is None and not getattr(args,'id',None):
            raise ValueError('rate requires a session id or --top [N]')
        if (args.unit or args.thread or args.outcome) and not (args.unit and args.thread and args.outcome):
            raise ValueError('rating needs --unit, --thread and --outcome')
    if args.command=='import' and not args.snapshot.expanduser().is_file():raise NotFound(f'snapshot not found: {args.snapshot}')


_SLOW_COMMANDS=frozenset(('refresh','sync-cloud','open','report','top','insights','cache','usage','activity','session','rate','outcomes','actions','hybrid','import','import-emissions','snapshot','collect','overhead'))


def _run_with_progress(args, done):
    from tokenatlas.history import History, is_lock_error
    try:
        _validate_command_args(args)
        start,end,max_age=_resolve_window_args(args)
        open_path=_output_path(args.html or args.db.parent/'report.html',args.db) if args.command=='open' else None
        standalone=_run_standalone_command(args,done)
        if standalone is not None:return standalone
        _check_history_preconditions(args)
        with History(args.db, read_only=_is_read_only_command(args)) as history:
            rc,result=_dispatch_with_history(args, history, start, end, max_age, open_path, done)
        if rc is not None:return rc
        done()
        if args.command in ('refresh','sync-cloud') and result['status']!='ok':return _check_refresh_status(args, result)
        emit(args.command,result);return 0
    except (OSError,ValueError,sqlite3.Error,ZoneInfoNotFoundError) as exc:
        if is_lock_error(exc):
            raise CLIError(f'database: {exc}',75,'Another tokenatlas process holds the database; retry shortly.') from exc
        raise


def _main(argv=None):
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(errors='replace')
    done_status=_statusline_dispatch(sys.argv[1:] if argv is None else argv)
    if done_status is not None:return done_status
    from tokenatlas import subscriptions
    if Path(sys.argv[0]).name.lower() in ('energy-monitor','energy-monitor.exe','energy-monitor-script.py'):
        print('energy-monitor is deprecated; use tokenatlas',file=sys.stderr)
    parser=_build_parser();args=parser.parse_args(argv)
    if args.command=='top' and args.plan is not None:
        args.plan=subscriptions._plan(args.plan)
        if args.plan is None:parser.error('--plan must not be empty')
    early=_run_early_command(args,parser)
    if early is not None:return early
    is_slow=args.command in _SLOW_COMMANDS or (args.command=='quota' and args.quota in ('show','calibrate','history'))
    owned=is_slow and progress.start()
    return _run_with_progress(args, lambda:progress.finish() if owned else None)


if __name__=='__main__':raise SystemExit(main())


sync_cloud = _sync_cloud
