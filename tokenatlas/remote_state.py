"""Per-host state written by remote_sync.sh (TOKEN-198): consecutive failures, last success and the back-off deadline.

The script keeps one tiny ``<tag>.sync-state`` file per host in ``~/.local/state/tokenatlas/remote``. This module only reads
them, for ``doctor`` and the report; a missing or unreadable file is simply no information."""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

_TAG = re.compile(r'[A-Za-z0-9_-]+')
_FILE = re.compile(r'([A-Za-z0-9_-]+)(?:\.([0-9a-f]+))?\.sync-state')  # <tag>.sync-state (legacy) or <tag>.<db hash>.sync-state


def _posix(path) -> str:
    """State is written by a bash script with POSIX separators: compare paths in that spelling (Path strings use backslashes on Windows)."""
    return str(path).replace('\\', '/')


def _default_db() -> str:
    # As remote_sync.sh resolves it: always the new directory name (the CLI moves a pre-rename agentmon directory there on its next run).
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return str(Path(base) / 'tokenatlas' / 'history.sqlite3')


def remote_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / '.local' / 'state' / 'tokenatlas' / 'remote'


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if epoch else None


def _backoff_max() -> int:
    """TOKENATLAS_BACKOFF_MAX as remote_sync.sh reads it (default 43200); the script rejects a bad value, so fall back here."""
    try:
        return int(os.environ.get('TOKENATLAS_BACKOFF_MAX') or 43200)
    except ValueError:
        return 43200


def read(home: Path | None = None, now: float | None = None, db: Path | None = None) -> list[dict]:
    """Per-host entries. With ``db``, only state written for that destination database (or legacy state without one)."""
    now = time.time() if now is None else now
    limit = _backoff_max()
    want = None if db is None else _posix(Path(db))
    found: dict[str, tuple[bool, dict]] = {}  # tag -> (from a per-database file, entry); a per-database file wins over a legacy one
    try:
        files = sorted(remote_dir(home).glob('*.sync-state'))
    except OSError:
        return []
    for path in files:
        match = _FILE.fullmatch(path.name)
        if not match:
            continue
        tag, hashed = match.group(1), match.group(2) is not None
        try:
            fields = dict(line.split('=', 1) for line in path.read_text().splitlines() if '=' in line)
            fails, last_ok, last_try, next_try = (int(fields.get(k) or 0) for k in ('fails', 'last_ok', 'last_try', 'next_try'))
            if want is not None and 'db' in fields and _posix(fields['db'] or _default_db()) != want:  # an empty db is the default database
                continue
            # A deadline beyond the longest back-off is not trusted (clock jump, lowered maximum): remote_sync.sh ignores it too.
            backing = 0 < next_try - now <= limit
            retry_at = _iso(next_try)  # validates the epoch inside the guard
            entry = dict(host=tag, consecutive_failures=fails, last_success=_iso(last_ok), last_attempt=_iso(last_try),
                         next_attempt=retry_at if backing else None, backing_off=backing)
        except (OSError, ValueError, OverflowError):
            continue
        if tag not in found or (hashed and not found[tag][0]):
            found[tag] = (hashed, entry)
    return [found[tag][1] for tag in sorted(found)]


def failing(entries) -> list[dict]:
    """The hosts to flag in a report: stable fields only, so an unchanged situation does not rebuild the report."""
    return [dict(host=e['host'], consecutive_failures=e['consecutive_failures'], last_success=e['last_success'])
            for e in entries or [] if e.get('consecutive_failures', 0) > 0]
