"""The one registry of supported harnesses and what each can report (TOKEN-248).

Every module that needs the harness list, a harness label, a source type or a resume command reads it here. `capabilities()` is the
machine-readable form that JSON outputs carry as a top-level `capabilities` map, so an agent can tell "this harness does not log that" (null /
"n/a" / "not_applicable") from "it logs it and the answer is none" (false / 0). No imports: safe to load from the CLI contract and the report.

Capability flags
  interrupt_logged       True when the harness's own logs record that the user stopped a turn; None when they never do (nothing is inferred)
  plan_meter             True when a plan quota meter can be read from the logs or statusline; None when not
  plan_source            where the plan name comes from: 'snapshot' (read from the logs), 'manual' (`plan set`), or 'n/a'
  credits                'chatgpt_credits' when ChatGPT credits apply, else 'not_applicable'
  cache_model            'explicit_ttl' (cache writes with a TTL), 'implicit' (provider-side, no writes) or 'none' (no comparable cache accounting)
  overhead_components    True when fixed-context components (system prompt, instruction files, skills) are read; None when not supported
  edits_shell_counted    True when shell and edit tool calls are counted per turn; None when not
  resume                 True when `tokenatlas` can print a resume command for a session
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

HARNESSES = {
    'claude': dict(label='Claude Code', agent='Claude', source_type='transcript', revision=3, resume=['claude', '--resume'],
                   interrupt_logged=True, plan_meter=True, plan_source='manual', credits='not_applicable', cache_model='explicit_ttl',
                   overhead_components=True, edits_shell_counted=True),
    'codex': dict(label='Codex', agent='Codex', source_type='rollout', revision=7, resume=['codex', 'resume'],
                  interrupt_logged=True, plan_meter=True, plan_source='snapshot', credits='chatgpt_credits', cache_model='none',
                  overhead_components=True, edits_shell_counted=True),
    'pi': dict(label='Pi', agent='Pi', source_type='session', revision=3, resume=['pi', '--session'],
               interrupt_logged=True, plan_meter=None, plan_source='n/a', credits='not_applicable', cache_model='none',
               overhead_components=None, edits_shell_counted=True),
    'opencode': dict(label='OpenCode', agent='OpenCode', source_type='database', revision=4, resume=['opencode', '--session'],
                     interrupt_logged=True, plan_meter=None, plan_source='n/a', credits='not_applicable', cache_model='none',
                     overhead_components=None, edits_shell_counted=True),
    'antigravity': dict(label='Antigravity', agent='Antigravity', source_type='conversation', revision=3, resume=['agy', '--conversation'],
                        interrupt_logged=None, plan_meter=True, plan_source='manual', credits='not_applicable', cache_model='implicit',
                        overhead_components=True, edits_shell_counted=True),
    'gemini': dict(label='Gemini CLI', agent='Gemini', source_type='session', revision=1, resume=['gemini', '--resume'],
                   interrupt_logged=None, plan_meter=None, plan_source='n/a', credits='not_applicable', cache_model='implicit',
                   overhead_components=None, edits_shell_counted=None),
    'mistral-vibe': dict(label='Mistral Vibe', agent='Mistral Vibe', source_type='session', revision=1, resume=['vibe', '--resume'],
                         interrupt_logged=None, plan_meter=None, plan_source='n/a', credits='not_applicable', cache_model='implicit',
                         overhead_components=None, edits_shell_counted=None),
}

# One line per harness for a usage view with no meter row for it: why there is none, or how one appears (TOKEN-251). Not a capability flag.
_NO_VENDOR_METER = 'no vendor meter in local logs; 429 rejections count under limit hits'
METER_NOTES = {
    'claude': 'no readings yet (tokenatlas statusline records them)',
    'codex': 'no readings yet (Codex writes them in every rollout)',
    'pi': _NO_VENDOR_METER,
    'opencode': _NO_VENDOR_METER,
    'antigravity': 'no continuous vendor meter; a meter row appears after a logged 429 rejection',
    'gemini': _NO_VENDOR_METER,
    'mistral-vibe': _NO_VENDOR_METER,
}

NAMES = tuple(HARNESSES)
CAPABILITY_KEYS = ('interrupt_logged', 'plan_meter', 'plan_source', 'credits', 'cache_model', 'overhead_components', 'edits_shell_counted', 'resume')
# Commands whose JSON carries the `capabilities` map (every command that reports per-harness data).
CAPABILITY_COMMANDS = frozenset(('usage', 'top', 'overhead', 'cache', 'doctor'))


def capabilities(names: Iterable[str] | None = None, resume: bool = True) -> dict[str, dict[str, Any]]:
    """{harness: {flag: value}} for `names` (default: all), JSON-ready. `resume=False` leaves that flag out (a shared report carries no commands)."""
    return {h: {**{k: HARNESSES[h].get(k) for k in CAPABILITY_KEYS if k != 'resume'}, **({'resume': True} if resume else {})}
            for h in (names or NAMES) if h in HARNESSES}


def supports(harness: str, flag: str) -> bool:
    """True when `harness` supports `flag` (a None / 'n/a' / 'not_applicable' value is unsupported)."""
    value = HARNESSES.get(harness, {}).get(flag)
    return value not in (None, False, 'n/a', 'not_applicable', 'none')


def plan_meter_names() -> tuple[str, ...]:
    """Harnesses whose plan quota windows can be read (Claude, Codex, Antigravity)."""
    return tuple(h for h in NAMES if HARNESSES[h].get('plan_meter'))


def meter_note(harness: str) -> str:
    """Why a harness has no plan meter row (or how one would appear), for the usage view; a generic line for an unknown harness."""
    return METER_NOTES.get(harness) or ('no readings yet' if HARNESSES.get(harness, {}).get('plan_meter') else _NO_VENDOR_METER)
