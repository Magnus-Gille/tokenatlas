"""Versioned CLI output and errors. No history/report imports (also used by help)."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo


class CLIError(ValueError):
    def __init__(self, message: str, status: int = 2, hint: str | None = None, command: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.hint = hint
        self.command = command


class NotFound(CLIError):
    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message, 3, hint)


class NoData(CLIError):
    def __init__(self, message: str | None = None, hint: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message or 'No observations match the selected range or filters.', 4,
                         hint or 'Run refresh --all, widen --start/--end, or remove filters.')
        if details:
            self.details = details  # JSON error.details, e.g. first_event/last_event of the whole history


def payload(command: str, data: Any) -> dict[str, Any]:
    from tokenatlas import harnesses
    extra = {'capabilities': harnesses.capabilities()} if command in harnesses.CAPABILITY_COMMANDS and isinstance(data, dict) and data.get('ok') is not False and 'capabilities' not in data and 'forgotten' not in data else {}
    return dict(data, **extra, schema=f'tokenatlas.{command}/1')


def emit(command: str, data: Any) -> None:
    from tokenatlas import labels, units
    print(json.dumps(payload(command, labels.annotate(command, units.add_aliases(data))), indent=2, sort_keys=True))


def error(command: str | None, exc: Exception, json_mode: bool) -> int:
    status = exc.status if isinstance(exc, CLIError) else (3 if isinstance(exc, FileNotFoundError) else 2 if isinstance(exc, ValueError) else 1)
    code = {1: 'internal', 2: 'usage', 3: 'not_found', 4: 'no_data', 75: 'locked'}.get(status, 'internal')
    hint = getattr(exc, 'hint', None) or ('See tokenatlas' + ('' if command=='cli' else ' '+command) + ' --help.' if status not in (1, 75) else 'Run tokenatlas doctor --json; report this failure with the command and diagnostics.')
    message = str(exc)
    if json_mode:
        print(json.dumps(payload(command, {'ok': False, 'error': {'code': code, 'message': message, 'hint': hint, **({'details': exc.details} if hasattr(exc,'details') else {})}})), file=sys.stderr)
    else:
        from tokenatlas.terminal import terminal_safe
        text = terminal_safe(message) if status == 75 else f'{code}: {terminal_safe(message)}'  # a lock keeps the plain 'database: ...' prefix
        print(f'{text}\nHint: {hint}', file=sys.stderr)
    return status


LOCAL = object()  # sentinel: naive dates take the platform's local UTC offset for that very date (DST-correct without an IANA key)


def iso_date(text: str, name: str, timezone: Any = 'UTC') -> datetime:
    try:
        value = datetime.fromisoformat(text.replace('Z', '+00:00'))
        return value if value.tzinfo else (value.replace(tzinfo=ZoneInfo(timezone)) if isinstance(timezone, str) else value.astimezone() if timezone is LOCAL else value.replace(tzinfo=timezone))
    except ValueError as exc:
        raise CLIError(f'--{name}: dates are ISO 8601, e.g. 2026-10-03 or 2026-10-03T14:00; optionally add Z or an offset.',
                       hint=f'Use --{name} 2026-10-03T14:00Z for UTC; without an offset the command timezone is used.') from exc


EXAMPLES = {
    '': 'tokenatlas refresh --all --json\n  tokenatlas top -n 1 --json',
    'refresh': 'tokenatlas refresh --all --json\n  tokenatlas refresh --harness codex --root /tmp/demo/codex --json',
    'sync-cloud': 'tokenatlas sync-cloud --json\n  tokenatlas refresh --all --cloud --json',
    'plan price': 'tokenatlas plan price set --harness claude 100\n  tokenatlas usage --days 30',
    'plan credits': 'tokenatlas plan credits set --harness codex 250\n  tokenatlas usage',
    'open': 'tokenatlas open --no-browser\n  tokenatlas open --no-refresh --json',
    'show': 'tokenatlas show --print-path\n  tokenatlas show --json',
    'snapshot': 'tokenatlas snapshot /tmp/history.sqlite3 --json',
    'import': 'tokenatlas import /tmp/history.sqlite3 --label demo --json',
    'report': 'tokenatlas report --start 2026-10-03 --end 2026-10-04 --json\n  tokenatlas report --html /tmp/report.html --json',
    'session': 'tokenatlas session codex:SESSION_ID --json',
    'rate': 'tokenatlas rate claude:SESSION_ID --json\n  tokenatlas rate claude:SESSION_ID --unit task-1 --thread claude:agent:AGENT_ID --outcome pass --json',
    'actions': 'tokenatlas actions --days 30\n  tokenatlas actions --start 2026-10-03 --end 2026-10-10 --json',
    'outcomes': 'tokenatlas outcomes --days 30\n  tokenatlas outcomes --start 2026-10-03 --end 2026-10-10 --json',
    'top': 'tokenatlas top -n 1 --start 2026-10-03 --end 2026-10-04 --json',
    'cache': 'tokenatlas cache --days 30\n  tokenatlas cache --json --top 5',
    'insights': 'tokenatlas insights --days 7 --json\n  tokenatlas insights --start 2026-10-03 --end 2026-10-04 --json',
    'usage': 'tokenatlas usage\n  tokenatlas usage --days 30 --harness codex --json\n  tokenatlas usage --days 30 --activity --history --messages --json',
    'activity': 'tokenatlas activity --days 30\n  tokenatlas activity --by week --harness claude --json',
    'overhead': 'tokenatlas overhead --refresh --json',
    'collect': 'tokenatlas collect --no-report --json',
    'schedule': 'tokenatlas schedule --status --json\n  tokenatlas schedule --every 30m --dry-run --json',
    'upgrade': 'tokenatlas upgrade --check --json\n  tokenatlas upgrade --yes --json',
    'statusline': 'tokenatlas statusline --setup',
    'quota': 'tokenatlas quota show --json',
    'quota calibrate': 'tokenatlas quota calibrate --harness claude --window 5h --used 52% --json',
    'quota set': 'tokenatlas quota set --harness claude --window 5h --budget-usd 100 --json',
    'quota show': 'tokenatlas quota show --json',
    'quota history': 'tokenatlas quota history --days 30\n  tokenatlas quota history --harness codex --json',
    'quota forget': 'tokenatlas quota forget --harness claude --window 5h --json',
    'plan': 'tokenatlas plan show --json',
    'plan set': 'tokenatlas plan set --harness claude max-5x --json',
    'plan remove': 'tokenatlas plan remove --harness claude --json',
    'plan show': 'tokenatlas plan show --json',
    'profile': 'tokenatlas profile provider show --json',
    'profile provider': 'tokenatlas profile provider show --json',
    'profile provider add': 'tokenatlas profile provider add local --json',
    'profile provider remove': 'tokenatlas profile provider remove local --json',
    'profile provider show': 'tokenatlas profile provider show --json',
    'view': 'tokenatlas view --json\n  tokenatlas view set --sections glance,turns,limits,quota-windows,facts\n  tokenatlas view default --period 30d --harness codex --plan team\n  tokenatlas view preset subscription\n  tokenatlas view export > my-view.json\n  tokenatlas view import my-view.json',
    'view set': 'tokenatlas view set --top 20 --lang sv --money-first',
    'view hide': 'tokenatlas view hide energy sessions',
    'view show': 'tokenatlas view show energy',
    'view default': 'tokenatlas view default --period 30d --harness codex --plan team',
    'view preset': 'tokenatlas view preset minimal',
    'view reset': 'tokenatlas view reset',
    'view export': 'tokenatlas view export > my-view.json',
    'view import': 'tokenatlas view import my-view.json',
    'doctor': 'tokenatlas doctor --json',
    'import-emissions': 'tokenatlas import-emissions /tmp/berget-emissions.jsonl --json',
    'calculate-emissions': 'tokenatlas calculate-emissions /tmp/emissions-input.json',
}

# Descriptions for options which predate the agent-facing help contract.
DESCRIPTIONS = {
    'harness': 'Harness to select; omitted includes all where supported.',
    'granularity': 'Time bucket size.', 'timezone': 'IANA timezone for buckets and dates without offsets.',
    'session': 'Exact session ID filter.', 'turn': 'Exact turn ID filter.',
    'effort': 'Exact reasoning effort filter.', 'provider': 'Exact provider filter.', 'agent': 'Exact stored agent label or name, which may differ from a thread ID. For thread IDs and ratings, use rate SESSION --json.',
    'out': 'Destination for the private SQLite snapshot.', 'snapshot': 'Source SQLite snapshot file.',
    'unit': 'Your unit-of-work label; omit to list rateable threads.',
    'thread': 'Thread key from rate output; repeat to combine threads into a unit.',
    'outcome': 'Recorded outcome; requires --unit and --thread.', 'note': 'Optional outcome note.',
    'limit': 'Maximum number of ranked turns.', 'by': 'Ranking metric.',
    'json': 'Write one versioned JSON result to stdout; errors are JSON on stderr (default: command normal output).',
    'setup': 'Print Claude Code settings snippet without changing settings.',
    'record_quota': 'Compatibility flag; quota recording is enabled by default.',
    'no_record_quota': 'Disable recording quota snapshots.',
    'budget_usd': 'Known list-price size of the window in USD.',
    'window': 'Quota window to select; omit to select all where supported.',
    'name': 'Local printable label (1–120 characters).',
    'activity': 'Include tool, MCP/plugin, skill, and lines-of-code activity read from local logs.',
    'history': 'Include 5-hour and weekly plan usage window history.',
    'messages': 'Include user turns and requests over time by model and surface.',
    'max_turns': 'Maximum number of largest turns (by tokens) to inspect from local logs.',
    'no_activity': 'With --html: skip local-log tool, skill, and lines-of-code activity scanning.',
}


class HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    pass


class Parser(argparse.ArgumentParser):
    """Examples and explicit defaults for every command, including nested ones."""
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault('formatter_class', HelpFormatter)
        super().__init__(*args, **kwargs)
        command = self.prog.removeprefix('tokenatlas').strip()
        self.epilog = 'Examples:\n  ' + EXAMPLES.get(command, 'tokenatlas --help')
        if not command:
            self.epilog += '\n\nAgent guide: docs/agents.md (task → command → JSON fields). Exit codes: 0 ok, 1 internal, 2 usage, 3 not found, 4 no data, 75 database locked. TOKENATLAS_NO_BROWSER=1 disables browser launch.'

    def format_help(self) -> str:
        for action in self._actions:
            if action.help is None and not isinstance(action, argparse._SubParsersAction):
                action.help = DESCRIPTIONS.get(action.dest, action.dest.replace('_', ' ').capitalize() + '.')
        return super().format_help()

    def error(self, message: str) -> None:
        raise CLIError(message, command=self.prog.split()[1] if len(self.prog.split()) > 1 else None)

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if status:
            raise CLIError((message or 'Invalid arguments.').removeprefix('usage: ').strip(), status)
        return super().exit(status, message)


def configure_json(parser: argparse.ArgumentParser) -> None:
    """Opt in at command level (not on the statusline stream)."""
    for action in parser._actions:
        if action.dest == 'json':action.default=argparse.SUPPRESS
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                if name == 'statusline':
                    continue
                if not any(a.dest == 'json' for a in sub._actions):
                    sub.add_argument('--json', action='store_true', help=DESCRIPTIONS['json'])
                configure_json(sub)
