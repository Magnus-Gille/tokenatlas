"""Tests for the Mistral Vibe local session importer (TOKEN-317)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tokenatlas import harnesses, pricing, why
from tokenatlas.history import History

ROOT = Path(__file__).resolve().parent


def _write_meta(base: Path, sid: str, payload: dict) -> Path:
    d = base / 'logs' / 'session' / 'unified' / sid
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'meta.json'
    p.write_text(json.dumps(payload), encoding='utf-8')
    return p


class VibeImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_discovery_and_env_root(self) -> None:
        m = _write_meta(self.base, 'sess-1', {'session_id': 'sess-1'})
        self.assertEqual(why.vibe_sources(self.base), [m])
        self.assertEqual(why.vibe_sources(self.base / 'logs' / 'session'), [m])
        self.assertEqual(why.vibe_sources(self.base / 'logs' / 'session' / 'unified'), [m])
        self.assertEqual(why.vibe_sources(m), [m])
        prev = os.environ.get('VIBE_HOME')
        os.environ['VIBE_HOME'] = str(self.base)
        try:
            root, src = why.harness_root('mistral-vibe')
            self.assertEqual(root, self.base / 'logs' / 'session')
            self.assertEqual(src, 'VIBE_HOME')
        finally:
            if prev is None:
                os.environ.pop('VIBE_HOME', None)
            else:
                os.environ['VIBE_HOME'] = prev

    def test_collect_normalizes_cached_input_and_is_content_blind(self) -> None:
        _write_meta(self.base, 's1', {
            'session_id': 's1',
            'start_time': '2026-12-30T12:18:47.490000+00:00',
            'end_time': '2026-12-30T12:29:42.054000+00:00',
            'environment': {'working_directory': '/Users/dev/repos/gille-inference'},
            'config': {'active_model': 'muse-glimmer-1.5-30b'},
            'runtime': 'local',
            'username': 'secret-user',
            'title': 'SECRET PROMPT TITLE',
            'first_prompt_preview': 'TOP SECRET PROMPT BODY',
            'token_usage': {
                'input_tokens': 1_302_277,
                'cached_input_tokens': 1_253_322,
                'output_tokens': 16_117,
                'total_tokens': 1_318_394,
            },
        })
        # Empty session (token_usage=None) must be skipped cleanly, not flagged malformed.
        _write_meta(self.base, 's-empty', {
            'session_id': 's-empty',
            'start_time': '2026-12-30T12:00:00+00:00',
            'end_time': '2026-12-30T12:01:00+00:00',
            'runtime': 'local',
            'token_usage': None,
        })
        # Malformed JSON is counted in diagnostics.
        bad = self.base / 'logs' / 'session' / 'unified' / 's-bad' / 'meta.json'
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text('{not json', encoding='utf-8')

        diag: dict = {}
        recs = why.collect_vibe(
            self.base / 'logs' / 'session',
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2027, 1, 1, tzinfo=timezone.utc),
            diagnostics=diag,
        )
        self.assertEqual(len(recs), 1)
        self.assertEqual(diag['malformed_lines'], 1)
        self.assertEqual(diag['unparsed_usage_lines'], 0)
        r = recs[0]
        self.assertEqual(r.harness, 'mistral-vibe')
        self.assertEqual(r.provider, 'local')
        self.assertEqual(r.model, 'muse-glimmer-1.5-30b')
        self.assertEqual(r.fresh_input, 1_302_277 - 1_253_322)
        self.assertEqual(r.cache_read, 1_253_322)
        self.assertEqual(r.cache_write, 0)
        self.assertEqual(r.output, 16_117)
        self.assertEqual(r.fresh_input + r.cache_read + r.output, 1_318_394)
        blob = repr(r)
        self.assertNotIn('SECRET', blob)
        self.assertNotIn('secret-user', blob)

    def test_refresh_idempotent_and_local_pricing_and_doctor(self) -> None:
        meta_path = _write_meta(self.base, 's1', {
            'session_id': 's1',
            'start_time': '2026-12-30T12:00:00+00:00',
            'end_time': '2026-12-30T12:10:00+00:00',
            'environment': {'working_directory': '/tmp/demo-repo'},
            'config': {'active_model': 'muse-glimmer-1.5-30b'},
            'runtime': 'local',
            'token_usage': {
                'input_tokens': 500_000,
                'cached_input_tokens': 475_000,
                'output_tokens': 5_000,
                'total_tokens': 505_000,
            },
        })
        old_mtime = meta_path.stat().st_mtime - 60
        os.utime(meta_path, (old_mtime, old_mtime))
        db = self.base / 'history.sqlite3'
        with History(db) as h:
            first = h.refresh('mistral-vibe', self.base / 'logs' / 'session')
            second = h.refresh('mistral-vibe', self.base / 'logs' / 'session')
            rows = h.records()
        self.assertEqual(first['status'], 'ok')
        self.assertEqual(first['observations_seen'], 1)
        self.assertEqual(second['files_skipped'], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['tokens']['fresh_input'], 25_000)
        self.assertEqual(rows[0]['tokens']['cache_read'], 475_000)
        self.assertEqual(rows[0]['tokens']['output'], 5_000)
        # Priced as local ($0 cloud spend) in the packaged price table.
        table = pricing.load_prices()
        priced = pricing.price_observation(rows[0], table)
        self.assertEqual(priced['status'], 'local')
        self.assertIsNone(priced['cost'])
        # Doctor CLI reports mistral-vibe capabilities.
        env = {**os.environ, 'HOME': str(self.base), 'VIBE_HOME': str(self.base)}
        proc = subprocess.run(
            [sys.executable, '-m', 'tokenatlas', '--db', str(db), 'doctor', '--json'],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertIn('mistral-vibe', doc['capabilities'])
        self.assertEqual(harnesses.HARNESSES['mistral-vibe']['label'], 'Mistral Vibe')


if __name__ == '__main__':
    unittest.main()
