"""Tests for TOKEN-97, TOKEN-98, and TOKEN-99 narrow proposals:
- `model_by_agent` observation fact (model x main/subagent cost table)
- `followup_turns` observation fact (cost share of follow-up turns in multi-turn sessions)
- `tokenatlas rate --top [N]` listing top-N costliest unrated turns with copy-ready commands
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tokenatlas import insights, pricing
from tokenatlas.history import History

ROOT = Path(__file__).resolve().parent


def _obs(
    oid: str,
    ts: str,
    *,
    model: str = 'claude-sonnet-4-5',
    session: str = 's1',
    turn_id: str | None = 't1',
    thread_kind: str = 'main',
    parent_session: str | None = None,
    fresh: int = 100_000,
    output: int = 10_000,
) -> dict:
    return {
        'id': oid,
        'id_synthetic': False,
        'ts': ts,
        'harness': 'claude',
        'provider': 'anthropic',
        'model': model,
        'session': session,
        'parent_session': parent_session,
        'thread_kind': thread_kind,
        'turn_id': turn_id,
        'project_id': '/tmp/proj',
        'project_label': 'proj',
        'tokens': {'fresh_input': fresh, 'cache_read': 0, 'cache_write': 0, 'output': output, 'reasoning': 0},
        'raw_usage': {},
        'complete': True,
    }


class ModelByAgentAndFollowupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.table = pricing.load_prices()

    def test_model_by_agent_emitted_with_main_and_subagent_and_omitted_without_subagent(self) -> None:
        main_only = [_obs('r1', '2026-12-30T10:00:00+00:00', model='claude-sonnet-4-5', thread_kind='main')]
        facts_main = {f['id']: f for f in insights.cost_facts(main_only, self.table)['facts']}
        self.assertNotIn('model_by_agent', facts_main)

        mixed = [
            _obs('r1', '2026-12-30T10:00:00+00:00', model='claude-sonnet-4-5', session='s1', turn_id='t1', thread_kind='main', fresh=200_000, output=10_000),
            _obs('r2', '2026-12-30T10:01:00+00:00', model='claude-haiku-4-5', session='sub1', parent_session='s1', turn_id=None, thread_kind='subagent', fresh=100_000, output=5_000),
        ]
        res = insights.cost_facts(mixed, self.table)
        by_id = {f['id']: f for f in res['facts']}
        self.assertIn('model_by_agent', by_id)
        rows = by_id['model_by_agent']['values']['rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]['name'], rows[0]['agent_kind']), ('claude-sonnet-4-5', 'main'))
        self.assertEqual((rows[1]['name'], rows[1]['agent_kind']), ('claude-haiku-4-5', 'subagent'))
        self.assertAlmostEqual(sum(r['share'] for r in rows), 1.0, places=6)
        text = insights.render_text(res)
        self.assertIn('Model by agent kind', text)
        self.assertIn('claude-sonnet-4-5 (main)', text)
        self.assertIn('claude-haiku-4-5 (subagent)', text)

    def test_followup_turns_counts_subsequent_turns_in_multi_turn_sessions(self) -> None:
        single = [_obs('r1', '2026-12-30T10:00:00+00:00', session='s1', turn_id='t1')]
        self.assertNotIn('followup_turns', {f['id'] for f in insights.cost_facts(single, self.table)['facts']})

        multi = [
            _obs('r1', '2026-12-30T10:00:00+00:00', session='s1', turn_id='t1', fresh=100_000, output=0),  # $0.30
            _obs('r2', '2026-12-30T10:05:00+00:00', session='s1', turn_id='t2', fresh=300_000, output=0),  # $0.90 follow-up
            _obs('r3', '2026-12-30T11:00:00+00:00', session='s2', turn_id='t1', fresh=100_000, output=0),  # $0.30 initial
        ]
        res = insights.cost_facts(multi, self.table)
        by_id = {f['id']: f for f in res['facts']}
        self.assertIn('followup_turns', by_id)
        v = by_id['followup_turns']['values']
        self.assertEqual((v['count'], v['turns'], v['sessions']), (1, 3, 1))
        self.assertAlmostEqual(v['cost'], 0.90, places=4)
        self.assertAlmostEqual(v['attributed_cost'], 1.50, places=4)
        self.assertAlmostEqual(v['share'], 0.60, places=4)
        text = insights.render_text(res)
        self.assertIn('Follow-up turns in multi-turn sessions', text)

    def test_cli_rate_top_lists_unrated_turns_and_excludes_rated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / 'claude' / 'projects' / 'p'
            proj.mkdir(parents=True)
            rows = [
                {'type': 'user', 'uuid': 'u1', 'sessionId': 's-big', 'cwd': '/tmp/proj', 'timestamp': '2026-12-30T10:00:00Z',
                 'message': {'role': 'user', 'content': 'big task'}},
                {'type': 'assistant', 'uuid': 'a1', 'requestId': 'req1', 'sessionId': 's-big', 'cwd': '/tmp/proj', 'timestamp': '2026-12-30T10:01:00Z',
                 'message': {'id': 'm1', 'model': 'claude-sonnet-4-5', 'role': 'assistant', 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 500_000, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 10_000}}},
                {'type': 'user', 'uuid': 'u2', 'sessionId': 's-small', 'cwd': '/tmp/proj', 'timestamp': '2026-12-30T11:00:00Z',
                 'message': {'role': 'user', 'content': 'small task'}},
                {'type': 'assistant', 'uuid': 'a2', 'requestId': 'req2', 'sessionId': 's-small', 'cwd': '/tmp/proj', 'timestamp': '2026-12-30T11:01:00Z',
                 'message': {'id': 'm2', 'model': 'claude-sonnet-4-5', 'role': 'assistant', 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 100_000, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 1_000}}},
            ]
            (proj / 's.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
            db = base / 'h.sqlite3'
            with History(db) as h:
                h.refresh('claude', base / 'claude' / 'projects')
            env = {**os.environ, 'HOME': str(base)}

            # Missing id and --top -> error exit 2
            bad = subprocess.run([sys.executable, '-m', 'tokenatlas', '--db', str(db), 'rate'],
                                 cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)

            # --top 5 --json returns both unrated sessions, costliest first
            proc = subprocess.run([sys.executable, '-m', 'tokenatlas', '--db', str(db), 'rate', '--top', '5', '--json'],
                                  cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data['schema'], 'tokenatlas.rate/1')
            self.assertEqual([c['session'] for c in data['candidates']], ['s-big', 's-small'])
            self.assertIn('tokenatlas rate s-big', data['candidates'][0]['command'])

            # Record an outcome for s-big in outcomes.jsonl, then --top should only show s-small
            (db.with_name('outcomes.jsonl')).write_text(json.dumps({
                'v': 1, 'root_session': 's-big', 'unit': 'u1',
                'threads': [{'harness': 'claude', 'session': 's-big'}], 'outcome': 'pass', 'note': '', 'ts': '2026-12-30T12:00:00Z',
            }) + '\n', encoding='utf-8')
            after = subprocess.run([sys.executable, '-m', 'tokenatlas', '--db', str(db), 'rate', '--top', '5', '--json'],
                                   cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(after.returncode, 0, after.stderr)
            self.assertEqual([c['session'] for c in json.loads(after.stdout)['candidates']], ['s-small'])

            # Text output works too
            txt = subprocess.run([sys.executable, '-m', 'tokenatlas', '--db', str(db), 'rate', '--top'],
                                 cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(txt.returncode, 0, txt.stderr)
            self.assertIn('Top 1 costliest unrated turns', txt.stdout)
            self.assertIn('tokenatlas rate s-small', txt.stdout)


if __name__ == '__main__':
    unittest.main()
