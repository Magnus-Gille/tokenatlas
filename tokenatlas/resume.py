"""How to get back into the conversation behind a ranked turn: a shell command per harness and, for Codex, a desktop deep link.

Built from stored (private) turn data only; both open the whole conversation, never a specific turn."""
from __future__ import annotations
import os
import re
import shlex
import subprocess

# An id goes into a command line, so it must not look like an option or carry shell-relevant bytes (quoting is a second line of defence).
SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
UUID = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
CONTROL = re.compile(r'[\x00-\x1f\x7f]')
# Each tool's own resume invocation (from its --help); Claude Code sessions are stored per project, so it needs the directory.
from tokenatlas import harnesses
COMMANDS: dict[str, list[str]] = {}
for _h, _v in harnesses.HARNESSES.items():
    _res = _v.get('resume')
    if isinstance(_res, (list, tuple)):
        COMMANDS[_h] = [str(x) for x in _res]


def _windows() -> bool:
    """The quoting platform when the caller does not say (patched by tests that compare POSIX command text on any OS)."""
    return os.name == 'nt'


def shell_command(cmd: list[str], windows: bool | None = None) -> str | None:
    """cmd quoted for the user's shell; on Windows None unless every argument is plain, since cmd.exe has no quoting that is safe for every
    character (&, |, ^, %, !, ...), so only the path is shown there."""
    if not (_windows() if windows is None else windows):
        return shlex.join(cmd)
    return None if any(re.search(r'[^\w\-.:\\/ ]', a) for a in cmd) else subprocess.list2cmdline(cmd)


def codex_link(session: object) -> str | None:
    """codex://threads/<id> for a Codex rollout's session_meta id; None unless it is UUID-shaped."""
    return f'codex://threads/{session}' if isinstance(session, str) and UUID.fullmatch(session) else None


def resume_command(harness: str, session: object, cwd: object = None, windows: bool | None = None) -> str | None:
    """`cd <cwd> && <tool> <resume> <id>` for the harness, or None when unknown, unsafe, or (Claude Code) the directory is missing."""
    base = COMMANDS.get(harness)
    if base is None or not isinstance(session, str) or not SAFE_ID.fullmatch(session):
        return None
    cwd_str = cwd if isinstance(cwd, str) and cwd.strip() else None
    if cwd_str is not None and CONTROL.search(cwd_str):
        return None
    if cwd_str is None and harness == 'claude':
        return None
    win = _windows() if windows is None else windows
    parts: list[str | None] = [shell_command([*base, session], windows=win)]
    if cwd_str is not None:
        parts.insert(0, shell_command(['cd', '/d', cwd_str] if win else ['cd', cwd_str], windows=win))
    if any(p is None for p in parts):
        return None
    return ' && '.join(p for p in parts if p is not None)


def resume_info(harness: str, session: object, cwd: object = None, windows: bool | None = None) -> dict[str, str | None] | None:
    """{'command': str|None, 'codex_link': str|None}, or None when neither is known."""
    info = {'command': resume_command(harness, session, cwd, windows), 'codex_link': codex_link(session) if harness == 'codex' else None}
    return info if info['command'] or info['codex_link'] else None
