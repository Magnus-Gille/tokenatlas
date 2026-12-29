"""Canonical provider plan metadata, without report or pricing dependencies."""


from __future__ import annotations

from typing import Any


def canonical(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def own_plan(record: dict[str, Any]) -> str | None:
    quota = record.get('quota')
    return canonical(quota.get('plan_type')) if isinstance(quota, dict) else None


def plan_of(record: dict[str, Any]) -> str | None:
    """Direct provider metadata wins over an additive inherited plan."""
    plan = own_plan(record) or canonical(record.get('plan'))
    return None if plan == 'unknown' else plan
