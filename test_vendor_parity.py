"""Unit tests for TOKEN-242 (quota_history), TOKEN-243 (messages_trend / enriched threads / by_project),
and TOKEN-244 (Antigravity 429 quota meters, Gemini vs Third-Party 5h/7d buckets, Claude statusline silence)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tokenatlas import pricing, quota_history, quota_status, usage

UTC = timezone.utc
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def make_rec(
    i,
    ts,
    *,
    harness='codex',
    provider='openai',
    model='gpt-6-sol',
    session='s1',
    parent_session=None,
    turn_id='t1',
    thread_kind='main',
    agent='main',
    origin='codex_cli_rs',
    effort=None,
    tariff=None,
    project_id='/work/acme',
    project_label='acme',
    fresh_input=1000,
    cache_read=0,
    cache_write=0,
    output=200,
    reasoning=0,
    quota=None,
    complete=True,
    id_synthetic=False,
):
    return {
        'id': f'r{i}',
        'harness': harness,
        'provider': provider,
        'model': model,
        'ts': ts,
        'session': session,
        'parent_session': parent_session,
        'turn_id': turn_id,
        'thread_kind': thread_kind,
        'agent': agent,
        'origin': origin,
        'effort': effort,
        'tariff': tariff,
        'project_id': project_id,
        'project_label': project_label,
        'tokens': {
            'fresh_input': fresh_input,
            'cache_read': cache_read,
            'cache_write': cache_write,
            'output': output,
            'reasoning': reasoning,
        },
        'quota': quota,
        'complete': complete,
        'id_synthetic': id_synthetic,
    }


class QuotaHistoryTests(unittest.TestCase):
    def setUp(self):
        self.table = pricing.load_prices()

    def test_reconstructs_5h_and_weekly_windows_merges_jitter_and_breaks_down_features_surfaces_threads(self):
        # Window 1 (Codex 5h, active, resets 15:00 with jitter 15:00:12 vs 14:59:51 -> merges to 15:00:00)
        q1 = {'status': 'allowed', 'limit_id': None, 'plan_type': 'pro', 'windows': [
            {'minutes': 300, 'used_percent': 35.0, 'resets_at': '2026-12-13T15:00:12+00:00'},
            {'minutes': 10080, 'used_percent': 22.0, 'resets_at': '2026-12-18T00:00:00+00:00'},
        ]}
        q2 = {'status': 'allowed', 'limit_id': None, 'plan_type': 'pro', 'windows': [
            {'minutes': 300, 'used_percent': 62.0, 'resets_at': '2026-12-13T14:59:51+00:00'},
            {'minutes': 10080, 'used_percent': 29.0, 'resets_at': '2026-12-18T00:00:20+00:00'},
        ]}
        # Window 2 (Codex 5h, completed earlier window, resets 08:00)
        q_old = {'status': 'allowed', 'limit_id': None, 'plan_type': 'pro', 'windows': [
            {'minutes': 300, 'used_percent': 88.0, 'resets_at': '2026-12-13T08:00:00+00:00'},
        ]}
        records = [
            make_rec(1, '2026-12-13T10:30:00+00:00', session='s-main', turn_id='t1', origin='Codex Desktop',
                     fresh_input=2000, cache_read=8000, output=500, quota=q1),
            make_rec(2, '2026-12-13T11:00:00+00:00', session='s-sub', parent_session='s-main', turn_id='t1',
                     thread_kind='subagent', agent='worker', origin='codex_exec',
                     fresh_input=1000, cache_read=4000, output=300, quota=q2),
            make_rec(3, '2026-12-13T11:15:00+00:00', session='s-rev', turn_id='t2', model='codex-auto-review',
                     origin='codex_cli_rs', fresh_input=500, cache_read=500, output=100, quota=None),
            make_rec(4, '2026-12-13T06:00:00+00:00', session='s-early', turn_id='t0', origin='codex_cli_rs',
                     fresh_input=4000, cache_read=1000, output=200, quota=q_old),
        ]
        assigned = [
            ('codex', 's-main', 't1', 'own'),
            ('codex', 's-main', 't1', 'rolled_up'),
            ('codex', 's-rev', 't2', 'own'),
            ('codex', 's-early', 't0', 'own'),
        ]
        view = quota_history.build_window_history(records, table=self.table, assigned=assigned, now=NOW)
        self.assertEqual(len(view['five_hour']), 2)
        self.assertEqual(len(view['weekly']), 1)

        # Newest first: active 15:00 window before completed 08:00 window
        active = view['five_hour'][0]
        completed = view['five_hour'][1]
        self.assertEqual(active['status'], 'active')
        self.assertEqual(active['peak_used_percent'], 62.0)
        self.assertEqual(active['requests'], 3)
        self.assertEqual(active['total_tokens'], (2000 + 8000 + 500) + (1000 + 4000 + 300) + (500 + 500 + 100))
        self.assertAlmostEqual(active['cache_read_share'], (8000 + 4000 + 500) / active['total_tokens'])
        # codex-auto-review is explicitly unpriced -> cost_complete is False, cost is still non-None for priced rows
        self.assertFalse(active['cost_complete'])
        self.assertIsNotNone(active['cost'])
        self.assertEqual(active['by_feature']['main']['requests'], 1)
        self.assertEqual(active['by_feature']['subagents']['requests'], 1)
        self.assertEqual(active['by_feature']['code_review']['requests'], 1)
        self.assertEqual(set(active['by_surface']), {'codex_app', 'codex_exec', 'codex_cli'})
        self.assertEqual([t['session'] for t in active['top_threads']], ['s-main', 's-rev'])

        self.assertEqual(completed['status'], 'completed')
        self.assertEqual(completed['peak_used_percent'], 88.0)
        self.assertEqual(completed['requests'], 1)

        wk = view['weekly'][0]
        self.assertEqual(wk['window'], '7d')
        self.assertEqual(wk['peak_used_percent'], 29.0)
        self.assertEqual(wk['requests'], 4)

        lines = quota_history.render_window_history_text(view, tz=UTC)
        rendered = '\n'.join(lines)
        self.assertIn('5-hour limits', rendered)
        self.assertIn('Weekly limits', rendered)
        self.assertIn('codex · pro', rendered)
        self.assertIn('features:', rendered)
        self.assertIn('surfaces:', rendered)

    def test_claude_sidecar_merges_with_429_hit_and_antigravity_429_splits_gemini_vs_third_party(self):
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / 'claude-quota.jsonl'
            sidecar.write_text('\n'.join([
                json.dumps({
                    'ts': '2026-12-13T10:30:00+00:00',
                    'session': 'c1',
                    'five_hour': {'used_percent': 85.0, 'resets_at': '2026-12-13T14:00:00+00:00'},
                    'seven_day': {'used_percent': 40.0, 'resets_at': '2026-12-19T14:00:00+00:00'},
                }),
            ]) + '\n', encoding='utf-8')
            records = [
                make_rec(1, '2026-12-13T10:20:00+00:00', harness='claude', provider='anthropic',
                         model='claude-sonnet-5-5', session='c1', turn_id='ct1', origin='cli',
                         fresh_input=5000, output=1000),
                make_rec(2, '2026-12-13T10:45:00+00:00', harness='antigravity', provider='google',
                         model='gemini-4-neon', session='ag1', turn_id='at1', origin='antigravity-app',
                         fresh_input=3000, cache_read=7000, output=500),
                make_rec(3, '2026-12-13T10:50:00+00:00', harness='antigravity', provider='anthropic',
                         model='claude-sonnet-5-5', session='ag2', turn_id='at2', origin='antigravity-ide',
                         fresh_input=2000, cache_read=2000, output=400),
            ]
            events = [
                # Claude 429 hitting the exact same 14:00 window as the sidecar
                make_rec(10, '2026-12-13T11:00:00+00:00', harness='claude', provider='anthropic',
                         model='claude-sonnet-5-5', session='c1', fresh_input=0, output=0,
                         quota={'status': 'rejected', 'reached': 'five_hour', 'resets_at': '2026-12-13T14:00:05+00:00',
                                'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-13T14:00:05+00:00'}]}),
                # Antigravity Gemini 429 (windows=[] like why._antigravity_limit_quota)
                make_rec(11, '2026-12-13T11:10:00+00:00', harness='antigravity', provider='google',
                         model='gemini-4-neon', session='ag1', fresh_input=0, output=0,
                         quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                                'resets_at': '2026-12-13T15:10:00+00:00', 'windows': []}),
                # Antigravity Third-Party weekly 429
                make_rec(12, '2026-12-13T11:20:00+00:00', harness='antigravity', provider='anthropic',
                         model='claude-sonnet-5-5', session='ag2', fresh_input=0, output=0,
                         quota={'status': 'rejected', 'reached': 'weekly', 'limit_id': 'third_party',
                                'resets_at': '2026-12-18T11:20:00+00:00', 'windows': []}),
            ]
            view = quota_history.build_window_history(
                records, events, table=self.table, claude_sidecar=sidecar, now=NOW,
            )

        by_5h = {(w['harness'], w['account']): w for w in view['five_hour']}
        self.assertIn(('claude', None), by_5h)
        self.assertEqual(by_5h[('claude', None)]['status'], 'rejected_hit')
        self.assertEqual(by_5h[('claude', None)]['peak_used_percent'], 100.0)
        self.assertEqual(by_5h[('claude', None)]['requests'], 1)

        self.assertIn(('antigravity', 'gemini'), by_5h)
        self.assertEqual(by_5h[('antigravity', 'gemini')]['status'], 'rejected_hit')
        self.assertEqual(by_5h[('antigravity', 'gemini')]['requests'], 1)
        self.assertEqual(by_5h[('antigravity', 'gemini')]['total_tokens'], 10500)

        by_7d = {(w['harness'], w['account']): w for w in view['weekly']}
        self.assertIn(('antigravity', 'third_party'), by_7d)
        self.assertEqual(by_7d[('antigravity', 'third_party')]['status'], 'rejected_hit')
        self.assertEqual(by_7d[('antigravity', 'third_party')]['requests'], 1)
        self.assertEqual(by_7d[('antigravity', 'third_party')]['total_tokens'], 4400)

        # Redaction preserves public 'gemini'/'third_party' accounts and aliases private sessions/projects
        redacted = quota_history.redact(
            view,
            shared=True,
            account_alias=lambda x: 'acct-redacted',
            plan_alias=lambda x: 'plan-redacted',
            project_alias=lambda x: 'Project 001',
            session_alias=lambda h, s: f'{h}-sess-1',
        )
        blob = json.dumps(redacted)
        self.assertNotIn('acme', blob)
        self.assertNotIn('ag1', blob)
        self.assertIn('gemini', blob)
        self.assertIn('third_party', blob)

    def test_claude_sidecar_none_plan_merges_with_plan_bearing_record_and_jitter_across_30s(self):
        # HIGH #1 + MEDIUM #4: sidecar (plan_type=None, 14:00:29.6) + record (plan_type='max', 14:00:30.4) -> ONE window
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / 'claude-quota.jsonl'
            sidecar.write_text(json.dumps({
                'ts': '2026-12-13T10:30:00+00:00',
                'session': 'c1',
                'five_hour': {'used_percent': 45.0, 'resets_at': '2026-12-13T14:00:29.600000+00:00'},
            }) + '\n', encoding='utf-8')
            records = [
                make_rec(1, '2026-12-13T11:00:00+00:00', harness='claude', provider='anthropic',
                         model='claude-sonnet-5-5', session='c1', turn_id='t1', origin='cli',
                         fresh_input=2000, output=500,
                         quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'max',
                                'windows': [{'minutes': 300, 'used_percent': 72.0, 'resets_at': '2026-12-13T14:00:30.400000+00:00'}]}),
            ]
            view = quota_history.build_window_history(records, table=self.table, claude_sidecar=sidecar, now=NOW)
        self.assertEqual(len(view['five_hour']), 1)
        w = view['five_hour'][0]
        self.assertEqual(w['plan_type'], 'max')
        self.assertEqual(w['peak_used_percent'], 72.0)
        self.assertEqual(w['requests'], 1)

    def test_repeated_resetless_rejections_cluster_into_one_window_or_attach_to_active(self):
        # HIGH #2: 4 reset-less Antigravity rejections over 15 minutes -> ONE window (not 4)
        events = [
            make_rec(i, f'2026-12-13T11:{10 + i * 3:02d}:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', session='ag1', fresh_input=0, output=0,
                     quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                            'resets_at': None, 'windows': []})
            for i in range(4)
        ]
        view = quota_history.build_window_history([], events, table=self.table, now=NOW)
        self.assertEqual(len(view['five_hour']), 1)
        self.assertEqual(view['five_hour'][0]['status'], 'rejected_hit')
        self.assertEqual(view['five_hour'][0]['observed_at'], '2026-12-13T11:19:00+00:00')

        # And if an active window with resets_at covers those rejections, they attach to it instead of spawning another
        active_event = make_rec(99, '2026-12-13T11:05:00+00:00', harness='antigravity', provider='google',
                                model='gemini-4-neon', session='ag1', fresh_input=0, output=0,
                                quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                                       'resets_at': '2026-12-13T15:00:00+00:00', 'windows': []})
        view_attached = quota_history.build_window_history([], [active_event, *events], table=self.table, now=NOW)
        self.assertEqual(len(view_attached['five_hour']), 1)
        self.assertEqual(view_attached['five_hour'][0]['resets_at'], '2026-12-13T15:00:00+00:00')
        self.assertEqual(view_attached['five_hour'][0]['observed_at'], '2026-12-13T11:19:00+00:00')

    def test_since_filter_and_bisect_trim_before_record_scan(self):
        # MEDIUM #6 + LOW #14: `since` filters before limit_5h slicing and bisect counts only in-window records
        records = []
        for day in range(1, 10):
            ts = f'2026-12-0{day}T10:00:00+00:00'
            reset = f'2026-12-0{day}T14:00:00+00:00'
            records.append(make_rec(
                day, ts, session=f's{day}', turn_id=f't{day}', fresh_input=day * 100, output=10,
                quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'pro',
                       'windows': [{'minutes': 300, 'used_percent': 10.0 * day, 'resets_at': reset}]},
            ))
        since_dt = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
        view = quota_history.build_window_history(records, table=self.table, limit_5h=2, since=since_dt, now=NOW)
        self.assertEqual([w['resets_at'] for w in view['five_hour']], [
            '2026-12-09T14:00:00+00:00',
            '2026-12-08T14:00:00+00:00',
        ])
        self.assertEqual([w['requests'] for w in view['five_hour']], [1, 1])
        self.assertEqual(view['five_hour'][0]['total_tokens'], 910)
        self.assertEqual(view['five_hour'][1]['total_tokens'], 810)

    def test_unlogged_usage_gap_hint_on_rejected_hit_below_25_percent_of_median(self):
        # Two normal full 5h windows (~$10 each) and one rejected_hit with tiny local cost (~$0.50).
        records = [
            make_rec(1, '2026-12-01T10:00:00+00:00', harness='claude', provider='anthropic', model='claude-opus-4-5',
                     session='s1', turn_id='t1', fresh_input=0, output=400_000,
                     quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'max',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-01T14:00:00+00:00'}]}),
            make_rec(2, '2026-12-02T10:00:00+00:00', harness='claude', provider='anthropic', model='claude-opus-4-5',
                     session='s2', turn_id='t2', fresh_input=0, output=400_000,
                     quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'max',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-02T14:00:00+00:00'}]}),
            make_rec(3, '2026-12-03T10:00:00+00:00', harness='claude', provider='anthropic', model='claude-opus-4-5',
                     session='s3', turn_id='t3', fresh_input=0, output=20_000,
                     quota={'status': 'rejected', 'reached': 'five_hour', 'limit_id': None, 'plan_type': 'max',
                            'resets_at': '2026-12-03T14:00:00+00:00', 'windows': []}),
        ]
        view = quota_history.build_window_history(records, table=self.table, now=NOW)
        by_reset = {w['resets_at']: w for w in view['five_hour']}
        flagged = by_reset['2026-12-03T14:00:00+00:00']
        self.assertTrue(flagged['unlogged_usage_likely'])
        self.assertIn('unlogged surface', flagged['coverage_note'])
        self.assertNotIn('unlogged_usage_likely', by_reset['2026-12-01T14:00:00+00:00'])
        text = '\n'.join(quota_history.render_window_history_text(view, tz=UTC))
        self.assertIn('note: Local logs show', text)

        # Shared redaction preserves gap hint fields while stripping private titles.
        flagged['top_threads'][0]['title'] = 'Secret thread title'
        flagged['top_threads'][0]['title_source'] = 'first_prompt'
        shared = quota_history.redact(view, shared=True, account_alias=lambda x: 'A1', plan_alias=lambda x: 'P1',
                                      project_alias=lambda x: 'PR1', session_alias=lambda h, s: 'S1')
        s_flagged = {w['resets_at']: w for w in shared['weekly'] + shared['five_hour']}['2026-12-03T14:00:00+00:00']
        self.assertTrue(s_flagged['unlogged_usage_likely'])
        self.assertIn('coverage_note', s_flagged)
        self.assertNotIn('title', s_flagged['top_threads'][0])
        self.assertNotIn('title_source', s_flagged['top_threads'][0])

        # With 0 local requests on rejected_hit and >= 2 positive full windows, still flags.
        zero_hit = make_rec(4, '2026-12-04T10:00:00+00:00', harness='claude', provider='anthropic', model='claude-opus-4-5',
                            session='s4', turn_id='t4', fresh_input=0, output=0,
                            quota={'status': 'rejected', 'reached': 'five_hour', 'limit_id': None, 'plan_type': 'max',
                                   'resets_at': '2026-12-04T14:00:00+00:00', 'windows': []})
        view_zero = quota_history.build_window_history(records[:2], [zero_hit], table=self.table, now=NOW)
        hit_row = {w['resets_at']: w for w in view_zero['five_hour']}['2026-12-04T14:00:00+00:00']
        self.assertTrue(hit_row['unlogged_usage_likely'])

        # With only 1 full window, never flags.
        view_one = quota_history.build_window_history(records[2:], table=self.table, now=NOW)
        self.assertNotIn('unlogged_usage_likely', view_one['five_hour'][0])

    def test_unlogged_usage_gap_hint_scopes_median_by_plan_type(self):
        # Switching Codex plans (Plus -> Pro): large Pro windows must not falsely flag full Plus windows.
        records = [
            make_rec(1, '2026-12-01T10:00:00+00:00', harness='codex', provider='openai', model='gpt-6-sol',
                     session='s1', turn_id='t1', fresh_input=0, output=100_000,
                     quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'plus',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-01T14:00:00+00:00'}]}),
            make_rec(2, '2026-12-02T10:00:00+00:00', harness='codex', provider='openai', model='gpt-6-sol',
                     session='s2', turn_id='t2', fresh_input=0, output=80_000,
                     quota={'status': 'rejected', 'reached': 'five_hour', 'limit_id': None, 'plan_type': 'plus',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-02T14:00:00+00:00'}]}),
            make_rec(3, '2026-12-03T10:00:00+00:00', harness='codex', provider='openai', model='gpt-6-sol',
                     session='s3', turn_id='t3', fresh_input=0, output=2_000_000,
                     quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'pro',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-03T14:00:00+00:00'}]}),
            make_rec(4, '2026-12-04T10:00:00+00:00', harness='codex', provider='openai', model='gpt-6-sol',
                     session='s4', turn_id='t4', fresh_input=0, output=2_000_000,
                     quota={'status': 'allowed', 'limit_id': None, 'plan_type': 'pro',
                            'windows': [{'minutes': 300, 'used_percent': 100.0, 'resets_at': '2026-12-04T14:00:00+00:00'}]}),
        ]
        view = quota_history.build_window_history(records, table=self.table, now=NOW)
        plus_hit = {w['resets_at']: w for w in view['five_hour']}['2026-12-02T14:00:00+00:00']
        self.assertEqual(plus_hit['plan_type'], 'plus')
        self.assertEqual(plus_hit['status'], 'rejected_hit')
        self.assertNotIn('unlogged_usage_likely', plus_hit)

        # Even a single full Plus rejected_hit beside two large Pro windows is not flagged.
        view_single_plus = quota_history.build_window_history(records[1:], table=self.table, now=NOW)
        plus_only = {w['resets_at']: w for w in view_single_plus['five_hour']}['2026-12-02T14:00:00+00:00']
        self.assertNotIn('unlogged_usage_likely', plus_only)

    def test_quota_history_titles_cli_and_enrichment(self):
        import contextlib, io
        from tokenatlas.__main__ import main
        from tokenatlas.history import History
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            db = base / 'history.sqlite3'
            log = base / 'desktop.jsonl'
            rows = [
                {'type': 'user', 'uuid': 'u1', 'timestamp': '2026-11-01T10:00:00Z', 'sessionId': 's1', 'cwd': str(base),
                 'message': {'role': 'user', 'content': 'Audit weekly limit sk-abcdefghijklmnop'}},
                {'type': 'assistant', 'uuid': 'a1', 'requestId': 'r1', 'timestamp': '2026-11-01T10:00:05Z', 'sessionId': 's1', 'cwd': str(base),
                 'message': {'role': 'assistant', 'id': 'm1', 'model': 'claude-opus-4-5', 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 1000, 'output_tokens': 200}, 'content': [{'type': 'text', 'text': 'done'}]}},
                {'type': 'system', 'uuid': 'q1', 'timestamp': '2026-11-01T10:05:00Z', 'sessionId': 's1', 'cwd': str(base),
                 'quotaLimits': {'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 1793545200}},
            ]
            log.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            with History(db) as h:
                h.refresh('claude', base)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(['--db', str(db), 'quota', 'history', '--titles', '--json'])
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertTrue(data['five_hour'])
            thr = data['five_hour'][0]['top_threads'][0]
            self.assertEqual(thr['title'], 'Audit weekly limit [redacted]')
            self.assertEqual(thr['title_source'], 'first_prompt')
            out_txt = io.StringIO()
            with contextlib.redirect_stdout(out_txt):
                rc = main(['--db', str(db), 'quota', 'history', '--titles'])
            self.assertEqual(rc, 0)
            self.assertIn('threads: Audit weekly limit [redacted]', out_txt.getvalue())


class QuotaStatusAntigravityTests(unittest.TestCase):
    def test_antigravity_429_events_appear_in_quota_status_and_usage_meters(self):
        events = [
            make_rec(1, '2026-12-13T11:50:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', fresh_input=0, output=0,
                     quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                            'resets_at': '2026-12-13T16:50:00+00:00', 'windows': []}),
            make_rec(2, '2026-12-13T11:40:00+00:00', harness='antigravity', provider='anthropic',
                     model='claude-sonnet-5-5', fresh_input=0, output=0,
                     quota={'status': 'rejected', 'reached': 'weekly', 'limit_id': 'third_party',
                            'resets_at': '2026-12-19T11:40:00+00:00', 'windows': []}),
        ]
        rows = quota_status.collect([], events, now=NOW)
        by_key = {(r['harness'], r['account'], r['minutes']): r for r in rows}
        self.assertIn(('antigravity', 'gemini', 300), by_key)
        self.assertEqual(by_key[('antigravity', 'gemini', 300)]['used_percent'], 100.0)
        self.assertIn(('antigravity', 'third_party', 10080), by_key)
        self.assertEqual(by_key[('antigravity', 'third_party', 10080)]['used_percent'], 100.0)

        ms = usage.meters(rows, NOW)
        self.assertEqual({(m['harness'], m['account'], m['window'], m['state']) for m in ms}, {
            ('antigravity', 'gemini', '5h', 'current'),
            ('antigravity', 'third_party', '7d', 'current'),
        })

    def test_resetless_antigravity_100_percent_meter_expires_after_window_length(self):
        # MEDIUM #7: 429 without resets_at at 06:00 (5h window) must be 'awaiting' at 12:00, not stuck at 100% forever
        old_event = make_rec(1, '2026-12-13T06:00:00+00:00', harness='antigravity', provider='google',
                             model='gemini-4-neon', fresh_input=0, output=0,
                             quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                                    'resets_at': None, 'windows': []})
        rows = quota_status.collect([], [old_event], now=NOW)
        self.assertEqual(len(rows), 1)
        m_expired = usage.meters(rows, NOW)[0]
        self.assertEqual(m_expired['state'], 'awaiting')
        self.assertIsNone(m_expired['used_percent'])
        self.assertEqual(m_expired['last_used_percent'], 100.0)

        # While still within 5h (e.g. at 06:20), it is active/current at 100%
        m_fresh = usage.meters(rows, datetime(2026, 12, 13, 6, 20, tzinfo=UTC))[0]
        self.assertEqual(m_fresh['state'], 'current')
        self.assertEqual(m_fresh['used_percent'], 100.0)


class MessagesTrendAndUsageParityTests(unittest.TestCase):
    def setUp(self):
        self.table = pricing.load_prices()

    def test_messages_trend_counts_distinct_turns_requests_models_surfaces_and_per_turn_averages(self):
        records = [
            # Day 1, turn 1: 1 main + 2 subagent requests -> 1 distinct turn, 3 requests
            make_rec(1, '2026-12-12T10:00:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', session='s1', turn_id='t1', origin='antigravity-app',
                     fresh_input=2000, cache_read=8000, output=1000),
            make_rec(2, '2026-12-12T10:01:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-hydrogen', session='sub1', parent_session='s1', turn_id='sub-t1',
                     thread_kind='subagent', origin='antigravity-app',
                     fresh_input=1000, cache_read=4000, output=500),
            make_rec(3, '2026-12-12T10:02:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-hydrogen', session='sub1', parent_session='s1', turn_id='sub-t1',
                     thread_kind='subagent', origin='antigravity-app',
                     fresh_input=1000, cache_read=4000, output=500),
            # Day 2, turn 2: Claude CLI
            make_rec(4, '2026-12-13T09:00:00+00:00', harness='claude', provider='anthropic',
                     model='claude-sonnet-5-5', session='c1', turn_id='ct1', origin='cli',
                     fresh_input=5000, output=1000),
            # Synthetic request must be excluded
            make_rec(5, '2026-12-13T09:05:00+00:00', harness='claude', provider='anthropic',
                     model='claude-sonnet-5-5', session='c1', turn_id='ct9', origin='cli',
                     fresh_input=999999, id_synthetic=True),
        ]
        assigned = [
            ('antigravity', 's1', 't1', 'own'),
            ('antigravity', 's1', 't1', 'rolled_up'),
            ('antigravity', 's1', 't1', 'rolled_up'),
            ('claude', 'c1', 'ct1', 'own'),
            ('claude', 'c1', 'ct9', 'own'),
        ]
        view = usage.messages_trend(records, assigned, self.table, by='day', tz=UTC, now=NOW)
        self.assertEqual(view['synthetic_identity_requests'], 1)
        self.assertEqual(view['totals']['turns'], 2)
        self.assertEqual(view['totals']['requests'], 4)
        self.assertEqual(view['totals']['total_tokens'], 11000 + 5500 + 5500 + 6000)
        self.assertAlmostEqual(view['totals']['tokens_per_turn'], 28000 / 2)
        self.assertIsNotNone(view['totals']['cost_per_turn'])

        self.assertEqual([b['bucket'] for b in view['buckets']], ['2026-12-12', '2026-12-13'])
        d1 = view['buckets'][0]
        self.assertEqual((d1['turns'], d1['requests']), (1, 3))
        surf_map = {s['surface']: s for s in d1['by_surface']}
        self.assertEqual(surf_map['antigravity_app']['requests'], 1)
        self.assertEqual(surf_map['subagents']['requests'], 2)

        text = '\n'.join(usage.render_messages_text(view))
        self.assertIn('Messages / turns per day', text)
        self.assertIn('2 turns', text)
        self.assertIn('By model:', text)
        self.assertIn('By surface:', text)

    def test_enriched_threads_by_project_antigravity_buckets_and_claude_silence_note(self):
        records = [
            # Antigravity Gemini inside 5h
            make_rec(1, '2026-12-13T10:00:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', session='ag1', turn_id='t1', origin='antigravity-app',
                     effort='high', project_id='/work/atlas', project_label='atlas',
                     fresh_input=4000, cache_read=10000, output=1000),
            # Same thread switches to Claude third-party inside 5h with fast tier
            make_rec(2, '2026-12-13T10:30:00+00:00', harness='antigravity', provider='anthropic',
                     model='claude-sonnet-5-5', session='ag1', turn_id='t2', origin='antigravity-cli',
                     effort='medium', tariff={'service_tier': 'standard'},
                     project_id='/work/atlas', project_label='atlas',
                     fresh_input=2000, cache_read=3000, output=500),
            # Antigravity Gemini 3 days ago (7d only, not 5h)
            make_rec(3, '2026-12-10T10:00:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-hydrogen', session='ag-old', turn_id='t0', origin='antigravity-ide',
                     project_id='/work/atlas', project_label='atlas',
                     fresh_input=1000, cache_read=2000, output=200),
            # Recent Claude request with NO statusline meter -> triggers claude_statusline_silent
            make_rec(4, '2026-12-13T09:00:00+00:00', harness='claude', provider='anthropic',
                     model='claude-sonnet-5-5', session='cl1', turn_id='c1', origin='claude-desktop',
                     project_id='/work/docs', project_label='docs',
                     fresh_input=3000, output=500),
        ]
        assigned = [
            ('antigravity', 'ag1', 't1', 'own'),
            ('antigravity', 'ag1', 't2', 'own'),
            ('antigravity', 'ag-old', 't0', 'own'),
            ('claude', 'cl1', 'c1', 'own'),
        ]
        events = [
            make_rec(9, '2026-12-13T11:30:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', session='ag1', fresh_input=0, output=0,
                     quota={'status': 'rejected', 'reached': 'individual_quota', 'limit_id': 'gemini',
                            'resets_at': '2026-12-13T16:30:00+00:00', 'windows': []}),
        ]
        thread_shares = {('antigravity', 'ag1'): {300: 14.0, 10080: 3.0}}
        built = usage.build(
            records, self.table, quota_rows=(), now=NOW, assigned=assigned,
            quota_events=events, thread_shares=thread_shares,
        )

        # Enriched thread fields
        ag1 = [r for r in built['threads']['rows'] if r['session'] == 'ag1'][0]
        self.assertEqual(len(ag1['model_mix']), 2)
        self.assertEqual(ag1['model_mix'][0]['model'], 'gemini-4-neon')
        self.assertAlmostEqual(sum(x['share'] for x in ag1['model_mix']), 1.0)
        self.assertEqual(ag1['efforts'], ['high', 'medium'])
        self.assertEqual(ag1['service_tiers'], ['standard'])
        self.assertEqual(ag1['surfaces'], ['antigravity_app', 'antigravity_cli'])
        self.assertEqual(ag1['quota_share_5h'], 14.0)
        self.assertEqual(ag1['quota_share_7d'], 3.0)

        # Antigravity 5h vs 7d Gemini vs Third-Party buckets
        ag = built['antigravity_buckets']
        self.assertIsNotNone(ag)
        self.assertEqual(ag['5h']['gemini']['requests'], 1)
        self.assertEqual(ag['5h']['gemini']['total_tokens'], 15000)
        self.assertEqual(ag['5h']['gemini']['latest_reset_at'], '2026-12-13T16:30:00+00:00')
        self.assertEqual(ag['5h']['third_party']['requests'], 1)
        self.assertEqual(ag['5h']['third_party']['total_tokens'], 5500)
        self.assertEqual(ag['7d']['gemini']['requests'], 2)
        self.assertEqual(ag['7d']['gemini']['total_tokens'], 18200)
        self.assertEqual(ag['7d']['third_party']['requests'], 1)

        # Per-project rollup with thread share
        projs = {p['project']: p for p in built['by_project']}
        self.assertEqual(set(projs), {'atlas', 'docs'})
        atlas = projs['atlas']
        self.assertEqual(atlas['requests'], 3)
        self.assertEqual([t['session'] for t in atlas['threads']], ['ag1', 'ag-old'])
        self.assertAlmostEqual(sum(t['project_share'] for t in atlas['threads']), 1.0)

        # Claude statusline silence detection + text rendering
        self.assertTrue(built['claude_statusline_silent'])
        text = usage.render_text(built, tz=UTC)
        self.assertIn('no active statusline reading', text)
        self.assertIn('Antigravity activity (Gemini vs Third-Party', text)
        self.assertIn('effort: high/medium', text)
        self.assertIn('quota: 5h 14%, 7d 3%', text)

        # With an active Claude statusline meter, silence note disappears
        active_meter = dict(
            harness='claude', account=None, plan_type=None, minutes=300, used_percent=25.0,
            resets_at='2026-12-13T15:00:00+00:00', observed_at='2026-12-13T11:55:00+00:00',
        )
        built_active = usage.build(records, self.table, quota_rows=[active_meter], now=NOW, assigned=assigned)
        self.assertFalse(built_active['claude_statusline_silent'])
        self.assertNotIn('no active statusline reading', usage.render_text(built_active, tz=UTC))

    def test_old_antigravity_only_does_not_print_empty_buckets_heading(self):
        old_ag = [
            make_rec(1, '2026-11-01T10:00:00+00:00', harness='antigravity', provider='google',
                     model='gemini-4-neon', session='ag-old', turn_id='t0', origin='antigravity-app',
                     fresh_input=1000, output=100),
        ]
        built = usage.build(old_ag, self.table, now=NOW)
        self.assertIsNotNone(built['antigravity_buckets'])
        self.assertNotIn('Antigravity activity (Gemini vs Third-Party', usage.render_text(built, tz=UTC))


if __name__ == '__main__':
    unittest.main()
