"""Shared wording for the time window a command reports on (TOKEN-251): the timezone label, the first/last event of the whole history and
the 'No data in this range' hint. Stdlib only; no history or report imports."""
from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import Any


def _t(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace('Z', '+00:00'))


def tz_label(tz: tzinfo | str | None) -> str:
    """An IANA key where there is one, else the zone's own name; None means the platform's local zone (its current abbreviation)."""
    if tz is None:
        return datetime.now().astimezone().tzname() or 'local'
    if isinstance(tz, str):
        return tz
    return getattr(tz, 'key', None) or tz.tzname(None) or str(tz)


def event_bounds(records: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """(first_event, last_event) as ISO 8601 strings over every record of the history; (None, None) when it is empty."""
    stamps = [(_t(r['ts']), r['ts']) for r in records if r.get('ts')]
    if not stamps:
        return None, None
    return min(stamps)[1], max(stamps)[1]


def day(value: object, tz: tzinfo | None) -> str:
    d = _t(value)
    return (d.astimezone(tz) if tz else d.astimezone()).strftime('%Y-%m-%d')


def empty_message(first: object, last: object, tz: tzinfo | None, command: str = 'usage') -> str:
    """'No data in this range. Last data: 2026-09-29; try --start 2026-09-22 (history 2026-03-01 to 2026-09-29).' Dates in `tz`."""
    lo = _t(last) - timedelta(days=7)
    return (f"No data in this range. Last data: {day(last, tz)}; try --start {day(lo.isoformat(), tz)} "
            f"(history has data from {day(first, tz)} to {day(last, tz)}, {tz_label(tz)}).")
