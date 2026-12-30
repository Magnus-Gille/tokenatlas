"""Tests for the hybrid L1 + local delegation net-savings view (TOKEN-317)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tokenatlas import hybrid, pricing
from tokenatlas.history import History

ROOT = Path(__file__).resolve().parent


def _obs(
    oid: str,
    ts: str,
    *,
    harness: str,
    provider: str,
    model: str,
    project: str,
    session: str,
    fresh: int,
    cache_read: int = 0,
    cache_write: int = 0,
    output: int = 0,
    started: str | None = None,
) -> dict:
    return {
        'id': oid,
        'ts': ts,
        'harness': harness,
        'provider': provider,
        'model': model,
        'project_id': project,
        'project_label': Path(project).name,
        'session': session,
        'session_started_at': started or ts,
        'tokens': {
            'fresh_input': fresh,
            'cache_read': cache_read,
            'cache_write': cache_write,
            'output': output,
            'reasoning': 0,
        },
        'raw_usage': {},
        'complete': True,
        'id_synthetic': False,
    }


class HybridNetSavingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.table = pricing.load_prices()

    def test_equivalent_cloud_cost_respects_cache_hit_rate(self) -> None:
        # Matches TOKEN-317 dogfooding math: 5.24M input @ 95.7% cache hit + 62k output
        # at claude-sonnet-4-5 ($3/M fresh, $0.30/M cache_read, $15/M output) ~= $3.12.
        ref = hybrid.resolve_ref_model(self.table, 'claude-sonnet-4-5')
        cache_read = round(5_240_000 * 0.957)
        fresh = 5_240_000 - cache_read
        cost = hybrid.equivalent_cloud_cost(
            {'fresh_input': fresh, 'cache_read': cache_read, 'cache_write': 0, 'output': 62_000},
            ref,
        )
        self.assertAlmostEqual(cost, 3.11, delta=0.05)

    def test_pairs_l1_overhead_in_same_project_and_computes_net_savings(self) -> None:
        proj = '/Users/dev/repos/gille-inference'
        other = '/Users/dev/repos/unrelated'
        records = [
            # Local M5 worker session: 2M input (95% cache hit) + 20k output -> avoided ~$1.17 at Sonnet-4.5
            _obs('loc1', '2026-12-30T12:10:00+00:00', harness='mistral-vibe', provider='local',
                 model='muse-glimmer-1.5-30b', project=proj, session='v1',
                 fresh=100_000, cache_read=1_900_000, output=20_000,
                 started='2026-12-30T12:00:00+00:00'),
            # L1 review in same project inside +/-30m pad: 50k fresh + 2k output -> $0.18 at Sonnet-4.5
            _obs('l1-1', '2026-12-30T12:20:00+00:00', harness='claude', provider='anthropic',
                 model='claude-sonnet-4-5', project=proj, session='c1',
                 fresh=50_000, cache_read=0, output=2_000),
            # L1 in unrelated project during same time -> must NOT be counted as overhead
            _obs('l1-other', '2026-12-30T12:15:00+00:00', harness='claude', provider='anthropic',
                 model='claude-sonnet-4-5', project=other, session='c2',
                 fresh=500_000, cache_read=0, output=20_000),
            # L1 in same project but outside +/-30m pad -> must NOT be counted
            _obs('l1-late', '2026-12-30T15:00:00+00:00', harness='claude', provider='anthropic',
                 model='claude-sonnet-4-5', project=proj, session='c3',
                 fresh=500_000, cache_read=0, output=20_000),
        ]
        view = hybrid.build(records, self.table, ref_model='claude-sonnet-4-5', pad_minutes=30)
        self.assertEqual(len(view['tasks']), 1)
        tot = view['totals']
        # Avoided: (100k*3 + 1.9M*0.3 + 20k*15) / 1e6 = 0.30 + 0.57 + 0.30 = $1.17
        self.assertAlmostEqual(tot['local']['avoided_cloud_usd'], 1.17, places=4)
        self.assertAlmostEqual(tot['local']['cache_hit_rate'], 0.95, places=4)
        # L1 overhead: (50k*3 + 2k*15) / 1e6 = 0.15 + 0.03 = $0.18
        self.assertEqual(tot['l1_overhead']['requests'], 1)
        self.assertAlmostEqual(tot['l1_overhead']['cost_usd'], 0.18, places=4)
        # Net savings: $1.17 - $0.18 = $0.99
        self.assertAlmostEqual(tot['net_savings']['usd'], 0.99, places=4)
        self.assertAlmostEqual(tot['net_savings']['roi_ratio'], 1.17 / 0.18, places=2)
        text = hybrid.render_text(view)
        self.assertIn('gille-inference', text)
        self.assertIn('$1.17', text)
        self.assertIn('$0.18', text)
        self.assertIn('$0.99', text)

    def test_cli_hybrid_json_and_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            meta_dir = base / 'logs' / 'session' / 'unified' / 'v-cli-1'
            meta_dir.mkdir(parents=True, exist_ok=True)
            (meta_dir / 'meta.json').write_text(json.dumps({
                'session_id': 'v-cli-1',
                'start_time': '2026-12-30T10:00:00+00:00',
                'end_time': '2026-12-30T10:15:00+00:00',
                'environment': {'working_directory': '/tmp/proj-x'},
                'config': {'active_model': 'muse-glimmer-1.5-30b'},
                'runtime': 'local',
                'token_usage': {
                    'input_tokens': 1_000_000,
                    'cached_input_tokens': 950_000,
                    'output_tokens': 10_000,
                    'total_tokens': 1_010_000,
                },
            }), encoding='utf-8')
            db = base / 'h.sqlite3'
            with History(db) as h:
                h.refresh('mistral-vibe', base / 'logs' / 'session')
            env = {**os.environ, 'HOME': str(base)}
            proc = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid', '--json'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload['schema'], 'tokenatlas.hybrid/1')
            self.assertEqual(payload['totals']['local']['sessions'], 1)
            self.assertGreater(payload['totals']['net_savings']['usd'], 0)
            proc_txt = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)
            self.assertIn('Hybrid L1 + local delegation net savings', proc_txt.stdout)


if __name__ == '__main__':
    unittest.main()
