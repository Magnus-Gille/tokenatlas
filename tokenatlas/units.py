"""Unit and cost-shape convention for CLI JSON (TOKEN-251). Additive: old keys keep their names and values.

* money: `cost_usd` is a float in USD list price (null when unknown, never 0). The older `cost` (float, or a
  `{"USD": x}` map in session/rate) stays as a deprecated alias.
* energy: `*_mwh` is milli-watt-hours (not megawatt-hours); `*_wh` is the same value in watt-hours.
* durations: `_s` seconds. Deprecated spellings get an `_s` twin (`last_snapshot_age_s`, `age_s`).
* shares and ratios are 0-1 (`share`, `*_share`); `*_percent` / `pct` are 0-100 and only kept as deprecated aliases or explicit percents.
"""
from __future__ import annotations

from typing import Any

# deprecated key -> (new key, factor)
RENAMES = {'last_snapshot_age': ('last_snapshot_age_s', 1), 'age_seconds': ('age_s', 1)}


def _num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _usd_of(cost: object, node: dict[str, Any]) -> tuple[bool, int | float | None]:
    """(found, value): the USD amount of an old-style `cost` value, or found=False when it is not USD."""
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        cur = node.get('currency')
        return (cur in (None, 'USD')), cost
    if cost is None:
        return True, None
    if isinstance(cost, dict):
        if not cost:
            return True, None
        if 'USD' in cost and (_num(cost['USD']) or cost['USD'] is None):
            return True, cost['USD']
    return False, None


# Keys whose value is a map that is not money even though it is named `cost` (overhead `excluded.cost`: exclusion-reason counts).
NOT_MONEY_PARENTS = frozenset({'excluded'})


def _apply_unit_renames(data: dict[str, Any], out: dict[str, Any]) -> None:
    for key, value in data.items():
        if (key == 'mwh' or key.endswith('_mwh')) and (_num(value) or value is None):
            out.setdefault(key[:-3] + 'wh', None if value is None else value / 1000)
        if key in RENAMES:
            new, factor = RENAMES[key]
            out.setdefault(new, None if value is None else value * factor)


def add_aliases(data: Any, parent: str | None = None) -> Any:
    """A copy of `data` with the convention's new keys next to the old ones. Never alters or removes an existing key."""
    if isinstance(data, list):
        return [add_aliases(v, parent) for v in data]
    if not isinstance(data, dict):
        return data
    out = {k: add_aliases(v, k) for k, v in data.items()}
    if 'cost' in data and 'cost_usd' not in data and parent not in NOT_MONEY_PARENTS:
        found, value = _usd_of(data['cost'], data)
        if found:
            out['cost_usd'] = value
    _apply_unit_renames(data, out)
    return out
