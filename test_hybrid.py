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

    def test_cli_hybrid_respects_days_start_and_end(self) -> None:
        """Regression test for TOKEN-318: --days/--start/--end must filter local sessions."""
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old_start = (now - timedelta(days=45, minutes=10)).isoformat()
        old_end = (now - timedelta(days=45)).isoformat()
        new_start = (now - timedelta(hours=2, minutes=10)).isoformat()
        new_end = (now - timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for sid, s_ts, e_ts in (('v-old', old_start, old_end), ('v-new', new_start, new_end)):
                d = base / 'logs' / 'session' / 'unified' / sid
                d.mkdir(parents=True, exist_ok=True)
                (d / 'meta.json').write_text(json.dumps({
                    'session_id': sid,
                    'start_time': s_ts,
                    'end_time': e_ts,
                    'environment': {'working_directory': '/tmp/proj-window'},
                    'config': {'active_model': 'muse-glimmer-1.5-30b'},
                    'runtime': 'local',
                    'token_usage': {'input_tokens': 100_000, 'cached_input_tokens': 90_000, 'output_tokens': 1_000, 'total_tokens': 101_000},
                }), encoding='utf-8')
            db = base / 'h.sqlite3'
            with History(db) as h:
                h.refresh('mistral-vibe', base / 'logs' / 'session')
            env = {**os.environ, 'HOME': str(base)}

            # --days 1 must exclude the 45-day-old session
            p_days = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid', '--days', '1', '--json'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(p_days.returncode, 0, p_days.stderr)
            d_days = json.loads(p_days.stdout)
            self.assertEqual(d_days['totals']['local']['sessions'], 1)
            self.assertEqual(d_days['tasks'][0]['local']['session_ids'], ['v-new'])

            # --start must exclude the 45-day-old session
            cutoff = (now - timedelta(days=1)).isoformat()
            p_start = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid', '--start', cutoff, '--json'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(p_start.returncode, 0, p_start.stderr)
            d_start = json.loads(p_start.stdout)
            self.assertEqual(d_start['totals']['local']['sessions'], 1)
            self.assertEqual(d_start['tasks'][0]['local']['session_ids'], ['v-new'])

            # --end before the new session must keep only the old session
            p_end = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid', '--end', cutoff, '--json'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(p_end.returncode, 0, p_end.stderr)
            d_end = json.loads(p_end.stdout)
            self.assertEqual(d_end['totals']['local']['sessions'], 1)
            self.assertEqual(d_end['tasks'][0]['local']['session_ids'], ['v-old'])

    def test_sibling_worktree_container_rolls_up_and_pairs_with_l1(self) -> None:
        """Regression test for TOKEN-318: <repo>-worktrees/<branch> rolls up to <repo> and pairs with L1."""
        from tokenatlas import projects
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repos = base / 'repos'
            repo = repos / 'gille-inference'
            (repo / '.git').mkdir(parents=True)
            (repo / '.git' / 'config').write_text(
                '[remote "origin"]\n\turl = https://github.com/Magnus-Gille/gille-inference.git\n',
                encoding='utf-8',
            )
            # Deleted worktree under sibling <repo>-worktrees/<branch> container
            wt_cwd = str(repos / 'gille-inference-worktrees' / 'dogfood-infer-769-tailscale')
            located = projects.locate(wt_cwd)
            self.assertIsNotNone(located)
            assert located is not None
            self.assertEqual(located['root'], str(repo))
            self.assertEqual(located['remote'], 'github.com/Magnus-Gille/gille-inference')
            self.assertEqual(located['worktree'], wt_cwd)

            # Resolver fallback also works without project_roots entry for the worktree, even with duplicate repo names
            roots = {
                'm1': {
                    str(repo): {'root': str(repo), 'remote': 'github.com/Magnus-Gille/gille-inference', 'worktree': None},
                    '/tmp/other/gille-inference': {'root': '/tmp/other/gille-inference', 'remote': None, 'worktree': None},
                }
            }
            res = projects.Resolver(roots, [('m1', str(repo)), ('m1', wt_cwd)])
            pid, _label, second = res.resolve('m1', wt_cwd)
            self.assertEqual(pid, 'git:github.com/Magnus-Gille/gille-inference')
            self.assertEqual(second, 'dogfood-infer-769-tailscale')

            # End-to-end CLI: mistral-vibe in deleted worktree pairs with Claude L1 in parent repo
            vibe_dir = base / 'vibe' / 'logs' / 'session' / 'unified' / 'v-wt-1'
            vibe_dir.mkdir(parents=True)
            (vibe_dir / 'meta.json').write_text(json.dumps({
                'session_id': 'v-wt-1',
                'start_time': '2026-12-30T14:05:00+00:00',
                'end_time': '2026-12-30T14:30:00+00:00',
                'environment': {'working_directory': wt_cwd},
                'config': {'active_model': 'muse-glimmer-1.5-30b'},
                'runtime': 'local',
                'token_usage': {'input_tokens': 2_000_000, 'cached_input_tokens': 1_900_000, 'output_tokens': 20_000, 'total_tokens': 2_020_000},
            }), encoding='utf-8')
            claude_proj = base / 'claude' / 'projects' / 'gi'
            claude_proj.mkdir(parents=True)
            (claude_proj / 'l1.jsonl').write_text(json.dumps({
                'type': 'assistant', 'uuid': 'u1', 'requestId': 'req1', 'sessionId': 'c-l1',
                'cwd': str(repo), 'timestamp': '2026-12-30T14:15:00Z',
                'message': {
                    'id': 'm1', 'model': 'claude-sonnet-4-5', 'role': 'assistant', 'stop_reason': 'end_turn',
                    'usage': {'input_tokens': 50_000, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 2_000},
                },
            }) + '\n', encoding='utf-8')
            db = base / 'h.sqlite3'
            with History(db) as h:
                h.refresh('mistral-vibe', base / 'vibe' / 'logs' / 'session')
                h.refresh('claude', base / 'claude' / 'projects')
                h.update_project_roots()
            env = {**os.environ, 'HOME': str(base)}
            proc = subprocess.run(
                [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'hybrid',
                 '--start', '2026-12-30T11:00:00Z', '--project', 'gille-inference', '--json'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(len(payload['tasks']), 1)
            task = payload['tasks'][0]
            self.assertEqual(task['project_id'], 'git:github.com/Magnus-Gille/gille-inference')
            self.assertEqual(task['l1_overhead']['requests'], 1)
            self.assertAlmostEqual(task['l1_overhead']['cost_usd'], 0.18, places=4)
            self.assertAlmostEqual(task['local']['avoided_cloud_usd'], 1.17, places=4)
            self.assertAlmostEqual(task['net_savings']['usd'], 0.99, places=4)


if __name__ == '__main__':
    unittest.main()
