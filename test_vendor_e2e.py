"""End-to-end checks of the vendor-parity surfaces (TOKEN-240..244) on the synthetic demo home, all five harnesses.

Each CLI call runs in a subprocess with an isolated HOME / XDG_STATE_HOME, so no real history or harness log is ever read.
"""
import base64
import gzip
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('demo_script', ROOT / 'scripts/demo.py')
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)

HARNESSES = {'claude', 'codex', 'pi', 'opencode', 'antigravity'}


def decode(html):
    packed = re.search(r'id="report-data"[^>]*>([^<]+)<', html).group(1)
    return json.loads(gzip.decompress(base64.b64decode(packed)))


class VendorParityE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name).resolve()
        cls.home = cls.base / 'home'
        demo.build_home(cls.home, 7)
        cls.env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(cls.home), 'USERPROFILE': str(cls.home),
                   'XDG_STATE_HOME': str(cls.base / 'state')}
        code, out, err = cls.cli('refresh', '--all')
        assert code == 0, (out, err)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def cli(cls, *args):
        run = subprocess.run([sys.executable, '-m', 'tokenatlas', *args], cwd=ROOT, env=cls.env, capture_output=True, text=True)
        return run.returncode, run.stdout, run.stderr

    def json(self, *args):
        code, out, err = self.cli(*args, '--json')
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_activity_json_covers_all_harnesses_with_loc_plugins_skills_and_buckets(self):
        data = self.json('activity', '--days', '3650')
        self.assertEqual(data['schema'], 'tokenatlas.activity/1')
        self.assertEqual({h['harness'] for h in data['loc_by_harness']}, HARNESSES)
        t = data['totals']
        self.assertGreater(t['lines_added'], 0)
        self.assertGreater(t['plugin_calls'], 0)
        self.assertGreater(t['skill_calls'], 0)
        self.assertEqual(t['net_lines'], t['lines_added'] - t['lines_removed'])
        self.assertEqual(sum(h['lines_added'] for h in data['loc_by_harness']), t['lines_added'])
        self.assertEqual({p['name'] for p in data['plugins']}, {'github', 'linear', 'playwright', 'munin'})
        self.assertTrue({'brainstorming', 'writing-plans', 'pdf'} <= {s['name'] for s in data['skills']})
        self.assertEqual(sum(b['lines_added'] for b in data['buckets']), t['lines_added'])
        coverage = data['coverage']
        self.assertLessEqual(coverage['turns_read'], coverage['turns_total'])
        # names only: no code, paths or prompt text anywhere in the payload
        blob = json.dumps(data)
        for leak in ('/Users/demo', str(self.home), 'def ', 'import '):
            self.assertNotIn(leak, blob)

    def test_activity_filters_and_week_buckets(self):
        one = self.json('activity', '--days', '3650', '--harness', 'antigravity')
        self.assertEqual({h['harness'] for h in one['loc_by_harness']}, {'antigravity'})
        weekly = self.json('activity', '--days', '3650', '--by', 'week')
        self.assertEqual(weekly['by'], 'week')
        self.assertLess(len(weekly['buckets']), len(self.json('activity', '--days', '3650')['buckets']))
        capped = self.json('activity', '--days', '3650', '--max-turns', '5')
        self.assertLessEqual(capped['coverage']['turns_sampled'], 5)
        self.assertGreater(capped['coverage']['turns_total'], 5)  # honest about what was not read

    def test_activity_text_has_the_four_tables_and_honest_notes(self):
        code, out, err = self.cli('activity', '--days', '3650')
        self.assertEqual(code, 0, err)
        for heading in ('Plugins / MCP', 'Skills', 'Top Tools', 'Lines of Code by Harness', 'Activity over Time'):
            self.assertIn(heading, out)
        self.assertIn('not a git diff', out)

    def test_quota_history_json_has_windows_with_feature_and_surface_breakdowns(self):
        data = self.json('quota', 'history', '--days', '3650')
        self.assertEqual(data['schema'], 'tokenatlas.quota_history/1')
        rows = data['five_hour'] + data['weekly']
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row['status'], ('active', 'completed', 'rejected_hit'))
            self.assertTrue({'by_feature', 'by_surface', 'top_threads', 'cost_complete', 'tokens_complete'} <= set(row))
            self.assertLessEqual(len(row['top_threads']), 3)
        self.assertEqual({r['minutes'] for r in data['five_hour']} | {300}, {300})
        self.assertEqual({r['minutes'] for r in data['weekly']} | {10080}, {10080})
        # newest first
        starts = [r['window_start'] for r in data['weekly'] if r['window_start']]
        self.assertEqual(starts, sorted(starts, reverse=True))

    def test_usage_flags_are_additive_and_the_default_payload_is_unchanged(self):
        plain = self.json('usage', '--days', '3650')
        full = self.json('usage', '--days', '3650', '--activity', '--history', '--messages')
        self.assertEqual(plain['schema'], full['schema'])  # tokenatlas.usage/1 stays compatible
        for key in ('activity', 'quota_history', 'messages'):
            self.assertNotIn(key, plain)
            self.assertIn(key, full)
        for key in ('totals', 'harnesses', 'models', 'threads', 'meters'):
            self.assertEqual(plain[key].keys() if isinstance(plain[key], dict) else len(plain[key]),
                             full[key].keys() if isinstance(full[key], dict) else len(full[key]), key)
        messages = full['messages']
        self.assertGreater(messages['totals']['turns'], 0)
        self.assertEqual(sum(b['turns'] for b in messages['buckets']), messages['totals']['turns'])
        surfaces = {x['surface'] for x in messages['totals']['by_surface']}
        self.assertTrue({'claude_cli', 'codex_cli', 'antigravity_app', 'antigravity_cli', 'antigravity_ide', 'subagents'} <= surfaces, surfaces)
        # requests and tokens are conserved by every breakdown; a turn that used two models/surfaces (e.g. main + subagents) is
        # counted in each, so those turn sums may exceed the total but never fall below it
        totals = messages['totals']
        for key in ('by_surface', 'by_model', 'by_harness'):
            self.assertEqual(sum(x['requests'] for x in totals[key]), totals['requests'], key)
            self.assertEqual(sum(x['total_tokens'] for x in totals[key]), totals['total_tokens'], key)
            self.assertGreaterEqual(sum(x['turns'] for x in totals[key]), totals['turns'], key)
        self.assertEqual({x['harness'] for x in messages['totals']['by_harness']}, HARNESSES)

    def test_report_private_has_all_blocks_and_shared_report_leaks_nothing(self):
        private, shared = self.base / 'private.html', self.base / 'shared.html'
        self.assertEqual(self.cli('report', '--html', str(private), '--private', '--json')[0], 0)
        self.assertEqual(self.cli('report', '--html', str(shared), '--json')[0], 0)
        p, s = decode(private.read_text(encoding='utf-8')), decode(shared.read_text(encoding='utf-8'))
        for key in ('activity', 'quota_history', 'messages_trend'):
            self.assertIn(key, p, key)
        self.assertNotIn('activity', s)  # a shared report carries no per-turn activity
        self.assertIn('quota_history', s)
        blob = json.dumps(s)
        for leak in (str(self.home), '/Users/demo', 'demo-sho', 'demo-acm', 'demo-orc', 'agy --conversation', 'codex://', 'brainstorming'):
            self.assertNotIn(leak, blob, leak)
        no_activity = self.base / 'noact.html'
        self.assertEqual(self.cli('report', '--html', str(no_activity), '--private', '--no-activity', '--json')[0], 0)
        self.assertNotIn('activity', decode(no_activity.read_text(encoding='utf-8')))

    def test_old_saved_view_gains_the_activity_section_unless_it_was_hidden(self):
        state = self.base / 'state' / 'tokenatlas'
        view = state / 'view.json'
        view.parent.mkdir(parents=True, exist_ok=True)
        code, out, err = self.cli('view', '--json')
        self.assertEqual(code, 0, err)
        self.assertIn('activity', json.loads(out)['sections'])
        self.assertEqual(self.cli('view', 'hide', 'activity')[0], 0)
        self.assertNotIn('activity', json.loads(self.cli('view', '--json')[1])['sections'])
        self.assertEqual(self.cli('view', 'show', 'activity')[0], 0)
        self.assertIn('activity', json.loads(self.cli('view', '--json')[1])['sections'])


if __name__ == '__main__':
    unittest.main()
