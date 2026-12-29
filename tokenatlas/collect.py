"""tokenatlas collect: one scheduled run (refresh, top text, report, remote sync, report) under a kernel lock."""
import contextlib
import io
import os
import sqlite3
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from tokenatlas import progress
from tokenatlas.terminal import terminal_safe

PACKAGED_SYNC=Path(__file__).with_name('remote_sync.sh')
GRACE=5  # seconds between TERM and KILL of the sync group; longer than remote_sync.sh's own 2 s
POLL=0.2  # seconds between checks for a noted signal while the sync runs
BUSY_RETRIES=3
BUSY_DELAY=5.0  # SQLite already waits up to history.BUSY_TIMEOUT_MS inside each attempt; this is the pause between attempts
LOCK_EXIT=75  # the CLI's exit code for a database lock (see __main__)


def _is_busy_error(exc):
    from tokenatlas.history import is_lock_error
    return is_lock_error(exc)


def _retry_busy(fn,label='step',retries=BUSY_RETRIES,delay=BUSY_DELAY):
    """Run fn() again when SQLite reports a busy/locked database, either as an exception or as the CLI's lock exit code."""
    for attempt in range(retries):
        try:rc=fn()
        except sqlite3.OperationalError as exc:
            if not _is_busy_error(exc):raise
            if attempt+1==retries:
                log(f'{label}: database lock error after {retries} attempts: {terminal_safe(exc)}')
                raise
        else:
            if rc!=LOCK_EXIT:return rc
            if attempt+1==retries:
                log(f'{label}: database lock error after {retries} attempts (exit {LOCK_EXIT})')
                return rc
        log(f'{label}: database busy; retry {attempt+2}/{retries} after {delay:.1f}s')
        time.sleep(delay)


def log(msg):
    with progress.suspend():print(f"{datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} collect: {msg}",file=sys.stderr,flush=True)  # diagnostics never contaminate the machine-readable result


def _note(msg):
    """log() that cannot fail the caller: a diagnostic write error (ENOSPC on the --json diagnostics file) is dropped."""
    with contextlib.suppress(OSError):log(msg)


def _lock(fd):
    """Take the exclusive non-blocking lock; False when another process holds it. The kernel drops it on exit or crash."""
    if os.name=='nt':
        import msvcrt
        os.lseek(fd,0,os.SEEK_SET)
        try:msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
        except OSError:return False
        return True
    import fcntl
    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:return False
    return True


def history_size(db):
    """Request count of the history database (read-only, for the log), or None when it cannot be read."""
    try:
        con=sqlite3.connect(Path(db).expanduser().absolute().as_uri()+'?mode=ro',uri=True)  # as_uri escapes '#', '?' and '%' so mode=ro always applies
        try:return con.execute('SELECT count(*) FROM observations').fetchone()[0]
        finally:con.close()
    except sqlite3.Error:return None


def _step(name,fn,db=None,tolerated=()):
    """Run fn() -> exit code (an exception is a failure); log one line with exit status and timing; return the code."""
    start=time.monotonic()
    with progress.step(name[:1].upper()+name[1:]) as shown:  # a terminal shows the step live; the log line below is unchanged
        try:rc=fn()
        except SystemExit as exc:rc=exc.code if isinstance(exc.code,int) else 1
        except Exception as exc:
            log(f'{name}: {"database lock error" if _is_busy_error(exc) else type(exc).__name__}: {terminal_safe(exc)}');rc=1
        shown.failed=bool(rc) and rc not in tolerated
    size=history_size(db) if db is not None else None
    log(f'{name} exit={rc} ({time.monotonic()-start:.1f}s)'+('' if size is None else f' requests={size}'))
    return rc


def _quiet(call,*argv):
    """Run a CLI command in-process with its stdout/stderr kept off the log, except stderr lines on failure."""
    out,err=io.StringIO(),io.StringIO()
    with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
        try:rc=call(list(argv))
        except SystemExit as exc:rc=exc.code if isinstance(exc.code,int) else 1
    if rc:
        for line in err.getvalue().splitlines()[-5:]:log(f'  {terminal_safe(line)}')
    return rc


def _kept_choice(db):
    """['-n',k,'--by',by] from the store's recorded choice (read with its safety checks), so collect keeps it and never raises k; None when there is no valid pair."""
    from tokenatlas import prompt_store
    k,by=prompt_store.load_meta(prompt_store.store_path(db))[1:]
    return ['-n',str(k),'--by',by] if prompt_store.valid_choice(k,by) else None


def _top_up_to_date(db, revision, history_token=None, machine=None, prices=None):
    from tokenatlas import prompt_store
    return prompt_store.up_to_date(prompt_store.store_path(db), revision, history_token, machine, prices)


def _hosts(args,state):
    if args.remote:return ' '.join(args.remote)
    if os.environ.get('REMOTE_HOSTS_OVERRIDE','').strip():return os.environ['REMOTE_HOSTS_OVERRIDE'].strip()
    try:return ' '.join((state/'remote-hosts').read_text().split())
    except OSError:return ''


class Terminated(BaseException):
    """Raised by the signal handler so the sync group is cleaned up before collect exits 128+signal."""
    def __init__(self,sig):super().__init__(sig);self.sig=sig


_DEFER={'depth':0,'pending':None}


def _on_signal(sig,_frame):
    if _DEFER['depth']:_DEFER['pending']=_DEFER['pending'] or sig;return
    raise Terminated(sig)


@contextlib.contextmanager
def _deferred():
    """Hold TERM/INT/HUP while a step must not stop half-way (starting the sync and taking charge of it, stopping its group); a signal that
    arrived meanwhile is raised as soon as the step is done."""
    _DEFER['depth']+=1
    try:yield
    finally:
        _DEFER['depth']-=1
        if not _DEFER['depth'] and _DEFER['pending']:
            sig,_DEFER['pending']=_DEFER['pending'],None
            raise Terminated(sig)


def _stop_group(proc,grace=GRACE):
    """TERM the sync's process group, wait up to grace s for every member to go (the leader is reaped as it exits), then KILL the group."""
    with contextlib.suppress(ProcessLookupError,PermissionError):os.killpg(proc.pid,signal.SIGTERM)
    deadline=time.monotonic()+grace
    while time.monotonic()<deadline:
        proc.poll()
        try:os.killpg(proc.pid,0)
        except (ProcessLookupError,PermissionError):break
        time.sleep(0.1)
    with contextlib.suppress(ProcessLookupError,PermissionError):os.killpg(proc.pid,signal.SIGKILL)
    proc.wait()


def _sync(script,hosts,timeout,db,lock_fd):
    """Run the remote sync script in its own session, holding the collect lock (the fd is inherited, so the lock lives until the whole
    tree is gone even if collect dies). On timeout or a signal: TERM the group, wait longer than the script's own 2 s grace, KILL it."""
    if not script.is_file():log(f'{script} not found');return 127
    # One group: remote_sync.sh must not use job control, so every descendant stays in the group that is signalled.
    # The sync learns that a TERM is this deadline (not a cancellation) from a marker file created before the TERM is sent.
    flag_dir=Path(tempfile.mkdtemp(prefix='tokenatlas-sync-'));flag=flag_dir/'timeout'
    env={**os.environ,'REMOTE_HOSTS_OVERRIDE':hosts,'TOKENATLAS_DB':str(db.absolute()),'TOKENATLAS_SINGLE_GROUP':'1','TOKENATLAS_SYNC_TIMEOUT_FLAG':str(flag)}
    # A signal never interrupts this function: it is noted, the group is stopped, and it is raised on the way out (no bytecode gap in which
    # the sync could be left running without its supervisor).
    try:
        with _deferred(),progress.suspend():  # the script prints to the inherited stdout/stderr: no live line may interleave with it
            from tokenatlas.install_lock import inherited_fds
            proc=subprocess.Popen(['bash',str(script)],env=env,start_new_session=True,stdout=sys.stderr,stderr=sys.stderr,pass_fds=(lock_fd,*inherited_fds()))
            deadline=time.monotonic()+timeout
            while True:
                if _DEFER['pending']:_stop_group(proc);return None
                left=deadline-time.monotonic()
                if left<=0:
                    try:  # whatever fails below (a diagnostic write on a full disk, the marker), the group must still be stopped
                        _note(f'remote sync: timeout after {timeout}s')
                        try:flag.touch()
                        except OSError as exc:_note(f'remote sync: cannot mark the timeout: {terminal_safe(exc)}')
                    finally:_stop_group(proc)
                    return 124
                try:return proc.wait(timeout=min(POLL,left))
                except subprocess.TimeoutExpired:pass
    finally:shutil.rmtree(flag_dir,ignore_errors=True)


def _locked_run(args,steps):
    from tokenatlas.install_lock import installation_lock, Busy
    try:
        with installation_lock():return _run(args,steps),None
    except Busy:
        log('collection or upgrade already running; skipped');return 0,'installation lock busy'
    except OSError as exc:
        log(f'cannot open installation lock: {terminal_safe(exc)}');return 1,None
    except Terminated as exc:
        log(f'terminated by signal {exc.sig}');return 128+exc.sig,None


def run(args):
    from tokenatlas.cli_contract import CLIError, emit
    steps=[]
    if not getattr(args,'json',False):return _locked_run(args,steps)[0]
    # Keep the complete diagnostics, including a remote script's output, without
    # mixing them into JSON. A real fd is needed by the sync subprocess.
    with tempfile.TemporaryFile(mode='w+',encoding='utf-8') as diagnostics:
        with contextlib.redirect_stderr(diagnostics):rc,skipped=_locked_run(args,steps)
        diagnostics.seek(0)
        data=dict(steps=steps,skipped=skipped or ('collection lock busy' if not steps and rc==0 else None),diagnostics=diagnostics.read())
    if rc:
        exc=CLIError('Collection failed.',rc if rc>=128 else 1,'Inspect error.details.steps and diagnostics; run tokenatlas doctor --json.')
        exc.details=data
        raise exc
    emit('collect',data)
    return 0


def _run(args,steps=None):
    from tokenatlas import prompt_store, shared
    from tokenatlas.__main__ import main,refresh_all
    from tokenatlas.history import History
    def step(name,fn):
        rc=_step(name,fn,db,tolerated=(4,) if name=='top' else ())
        tolerated=rc==4 and name=='top'
        if steps is not None:
            item=dict(name=name,exit_code=rc,ok=rc==0 or tolerated)
            if tolerated:item['skipped']='no_data'
            steps.append(item)
        return 0 if tolerated else rc
    db=args.db.expanduser();state=db.parent
    try:state.mkdir(parents=True,exist_ok=True);lock=open(state/'collect.lock','a+')
    except OSError as exc:log(f'cannot open lock in {state}: {exc}');return 1
    with lock,shared.scope():  # top and report read one loaded history while it is unchanged (TOKEN-189)
        if not _lock(lock.fileno()):log('already running');return 0
        for name in ('SIGTERM','SIGINT','SIGHUP'):
            if hasattr(signal,name):signal.signal(getattr(signal,name),_on_signal)
        def refresh():
            def write_refresh():
                with History(db) as history:result=refresh_all(history)
                return 0 if result['status']=='ok' else 1
            return _retry_busy(write_refresh,'refresh')
        def report():  # at most one build an hour while only the data changes (an option or privacy change always rebuilds)
            return lambda:_retry_busy(lambda:_quiet(main,'--db',str(db),'report','--html',str(state/'report.html'),'--private','--if-changed','--max-age','1h','--lang',args.lang),'report')
        failed=step('refresh',refresh)!=0
        try:
            from tokenatlas import statusline
            imported=statusline.import_claude_desktop_quota(db)
            if imported:log(f'claude-desktop quota: imported {imported} new reading(s)')
        except (OSError,ValueError) as exc:
            log(f'claude-desktop quota: skipped: {terminal_safe(exc)}')
        from tokenatlas import cloud_sync
        cloud_flag=getattr(args,'cloud',None)
        if cloud_flag is True or (cloud_flag is None and cloud_sync.is_configured()):
            from tokenatlas.__main__ import sync_cloud as _sync_cloud
            def sync_cloud_step():
                def write_cloud():
                    with History(db) as history:res=_sync_cloud(history,db)
                    return 0 if res.get('status')=='ok' else 1
                try:return _retry_busy(write_cloud,'sync-cloud')
                except cloud_sync.CloudSyncError as exc:
                    log(f'sync-cloud: skipped: {terminal_safe(exc)}')
                    return 2
            cloud_rc=_step('sync-cloud',sync_cloud_step,db,tolerated=(2,))
            if steps is not None:
                item=dict(name='sync-cloud',exit_code=cloud_rc,ok=cloud_rc==0)
                if cloud_rc==2:item['skipped']='unreachable'
                steps.append(item)
            if cloud_rc not in (0,2):failed=True
        if prompt_store.store_path(db).exists():
            choice=_kept_choice(db)
            if choice is None:log(f'top: skipped: {prompt_store.store_path(db)} has no valid recorded k/by; choose one with tokenatlas top --keep-text -n N (or --forget-text)');failed=True
            else:
                def top_revision():
                    with History(db,read_only=True) as history:
                        return history.revision,history.revision_token,history.machine
                try:
                    current_revision,history_token,machine=_retry_busy(top_revision,'top revision')
                    from tokenatlas import budget,pricing
                    prices=budget.table_id(pricing.load_prices())
                    up_to_date=_top_up_to_date(db,current_revision,history_token,machine,prices)
                except (sqlite3.Error,ValueError,OSError) as exc:
                    failed=True
                    log(f'top: skipped: revision check failed: {"database lock error" if _is_busy_error(exc) else type(exc).__name__}: {terminal_safe(exc)}')
                else:
                    if up_to_date:
                        log('top: skipped: history revision and stored choice are unchanged')
                        if steps is not None:steps.append(dict(name='top',exit_code=0,ok=True,skipped='unchanged'))
                    else:failed|=step('top',lambda:_retry_busy(lambda:_quiet(main,'--db',str(db),'top','--keep-text',*choice),'top'))!=0
        if not args.no_report:failed|=step('report',report())!=0
        hosts=_hosts(args,state)
        if hosts:
            script=Path(args.remote_sync or os.environ.get('TOKENATLAS_REMOTE_SYNC') or PACKAGED_SYNC)
            if os.name=='nt':log('remote sync skipped: bash is not assumed on Windows')
            else:
                failed|=step('remote sync',lambda:_sync(script,hosts,args.sync_timeout,db,lock.fileno()))!=0
                if not args.no_report:failed|=step('report after sync',report())!=0  # partial imports show up even after a failed sync
        return int(failed)
