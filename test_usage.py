import os
import unittest
from datetime import datetime, timezone

from tokenatlas import pricing, usage

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def rec(harness='claude', model='claude-sonnet-5-5', provider='anthropic', i=0, **tokens):
    base = dict(fresh_input=0, cache_read=0, cache_write=0, output=0)
    base.update(tokens)
    return dict(id=f'r{i}', harness=harness, provider=provider, model=model, ts='2026-12-08T10:00:00+00:00', tokens=base, complete=True)


class UsageBuildTests(unittest.TestCase):
    def test_totals_shares_and_groups(self):
        records = [rec(fresh_input=100, output=50, i=1), rec(cache_read=800, i=2), rec('codex', 'gpt-6-sol', 'openai', i=3, fresh_input=50)]
        out = usage.build(records, pricing.load_prices(), now=NOW)
        t = out['totals']
        self.assertEqual(t['total_tokens'], 1000)
        self.assertEqual(t['tokens']['cache_read'], 800)
        self.assertAlmostEqual(t['token_shares']['cache_read'], 0.8)
        self.assertEqual([h['harness'] for h in out['harnesses']], ['claude', 'codex'])
        self.assertAlmostEqual(sum(g['token_share'] for g in out['models']), 1.0)

    def test_unpriced_model_is_lower_bound_not_zero_cost(self):
        out = usage.build([rec(model='no-such-model-xyz', fresh_input=10)], pricing.load_prices(), now=NOW)
        self.assertFalse(out['totals']['cost_complete'])
        self.assertEqual(out['totals']['unpriced_requests'], 1)
        self.assertIn('≥', usage.render_text(out))

    def test_cost_by_class_and_price_status(self):
        recs = [rec(fresh_input=1000, cache_read=1_000_000, cache_write=0, output=1000, i=1),
                rec('opencode', 'big-pickle', 'opencode', i=2, fresh_input=500),
                rec('opencode', 'qwen3:8b', 'ollama', i=3, fresh_input=500),
                rec(model='no-such-model-xyz', i=4, fresh_input=10),
                rec(model='no-such-model-xyz', i=5, fresh_input=10)]
        out = usage.build(recs, pricing.load_prices(), now=NOW)
        by = {g['model']: g for g in out['models']}
        self.assertEqual(by['claude-sonnet-5-5']['price_status'], 'priced')
        self.assertEqual(by['big-pickle']['price_status'], 'free')
        self.assertEqual(by['qwen3:8b']['price_status'], 'local')
        self.assertEqual(by['no-such-model-xyz']['price_status'], 'missing')
        self.assertEqual(by['no-such-model-xyz']['price_status_counts']['missing'], 2)
        c = out['totals']['cost_by_class']
        self.assertFalse(c['complete'])  # lower bound: unpriced requests exist
        self.assertAlmostEqual(sum(c['shares'].values()), 1.0)
        self.assertTrue(all(0 <= v <= 1 for v in c['shares'].values()))
        self.assertGreater(c['shares']['cache_read'], 0)
        self.assertLess(c['shares']['cache_read'], 0.95)  # 95% of tokens, far less of the price
        text = usage.render_text(out)
        self.assertIn('cost mix', text)
        self.assertIn('unpriced 2/2 req', text)
        self.assertIn('free', text)
        self.assertIn('local', text)

    def test_cost_by_class_incomplete_when_a_request_is_incomplete(self):
        recs = [rec(fresh_input=1000, i=1), dict(rec(fresh_input=1000, i=2), complete=False)]
        out = usage.build(recs, pricing.load_prices(), now=NOW)
        self.assertFalse(out['totals']['cost_complete'])
        self.assertFalse(out['totals']['cost_by_class']['complete'])
        self.assertFalse(out['models'][0]['cost_by_class']['complete'])
        self.assertIn('priced part only', usage.render_text(out))

    def test_group_status_without_priced_kinds_is_not_partial(self):
        self.assertEqual(usage._group_status({'free': 1, 'missing': 1}), 'missing')
        self.assertEqual(usage._group_status({'free': 1, 'local': 1}), 'local')
        self.assertEqual(usage._group_status({'local': 1, 'missing': 2}), 'missing')
        self.assertEqual(usage._group_status({'priced': 1, 'missing': 1}), 'partial')
        self.assertEqual(usage._group_status({'priced': 1, 'free': 1}), 'priced')

    def test_free_in_another_currency_is_not_free(self):
        self.assertEqual(usage._request_status({'status': 'free'}, None), 'missing')
        self.assertEqual(usage._request_status({'status': 'free'}, 0.0), 'free')

    def test_harness_and_totals_rows_use_the_status_wording(self):
        out = usage.build([rec('opencode', 'big-pickle', 'opencode', i=1, fresh_input=500)], pricing.load_prices(), now=NOW)
        self.assertEqual(out['harnesses'][0]['price_status'], 'free')
        self.assertEqual(out['totals']['price_status'], 'free')
        text = usage.render_text(out)
        self.assertNotIn('≥$0.00', text)
        self.assertIn('list price $0.00 (free ($0 list price))', text)
        out = usage.build([rec('opencode', 'qwen3:8b', 'ollama', i=1, fresh_input=500)], pricing.load_prices(), now=NOW)
        text = usage.render_text(out)
        self.assertNotIn('$0.00', text)
        self.assertIn('list price local (local model, no list price)', text)

    def test_partly_unpriced_model_is_partial(self):
        recs = [rec(fresh_input=10, i=1), rec(model='claude-sonnet-5-5', i=2, fresh_input=10)]
        recs[1]['tariff'] = {'speed': 'bogus'}  # an unknown speed has no price
        out = usage.build(recs, pricing.load_prices(), now=NOW)
        g = out['models'][0]
        self.assertEqual(g['price_status'], 'partial')
        self.assertIn('unpriced 1/2 req', usage.render_text(out))

    def test_empty_has_no_division_by_zero(self):
        out = usage.build([], pricing.load_prices(), now=NOW)
        self.assertEqual(out['totals']['total_tokens'], 0)
        self.assertIsNone(out['totals']['token_shares']['output'])
        usage.render_text(out)


class HonestyTests(unittest.TestCase):
    def test_synthetic_identity_is_in_no_total_or_thread(self):
        a, b = rec(fresh_input=100, i=1), rec(fresh_input=500, i=2)
        b['id_synthetic'] = True
        assigned = [('claude', 's', 't', 'own')] * 2
        out = usage.build([a, b], pricing.load_prices(), now=NOW, assigned=assigned)
        self.assertEqual(out['totals']['total_tokens'], 100)
        self.assertEqual(out['totals']['synthetic_identity_requests'], 1)
        self.assertEqual(out['threads']['rows'][0]['total_tokens'], 100)

    def test_incomplete_request_makes_tokens_and_cost_lower_bounds(self):
        r = rec(output=100, i=1)
        r['complete'] = False
        out = usage.build([r], pricing.load_prices(), now=NOW)
        self.assertFalse(out['totals']['tokens_complete'])
        self.assertFalse(out['models'][0]['cost_complete'])
        self.assertIn('≥', usage.render_text(out, timezone.utc))

    def test_group_with_no_priced_request_has_null_cost(self):
        out = usage.build([rec(i=1, fresh_input=10), rec(model='no-such-model-xyz', i=2, fresh_input=10)], pricing.load_prices(), now=NOW)
        free = [g for g in out['models'] if g['model'] == 'no-such-model-xyz'][0]
        self.assertIsNone(free['cost'])
        self.assertIsNone(free['cost_share'])

    def test_same_model_through_two_providers_is_disambiguated(self):
        out = usage.build([rec('pi', 'm', 'a', i=1, fresh_input=1), rec('pi', 'm', 'b', i=2, fresh_input=1)], pricing.load_prices(), now=NOW)
        text = usage.render_text(out, timezone.utc)
        self.assertIn('m (a)', text)
        self.assertIn('m (b)', text)

    def test_inferred_counter_identity_is_kept(self):
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=1.0, inferred_account=1,
                   resets_at='2026-12-08T15:00:00+00:00', observed_at='2026-12-08T11:55:00+00:00')
        self.assertEqual(usage.meters([row], NOW)[0]['inferred_account'], 1)
        self.assertIn('counter 2', usage.render_text(usage.build([], pricing.load_prices(), [row], now=NOW), timezone.utc))


class MeterTests(unittest.TestCase):
    def row(self, **kw):
        base = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=64.0,
                    resets_at='2026-12-08T15:00:00+00:00', observed_at='2026-12-08T11:55:00+00:00')
        base.update(kw)
        return base

    def state(self, **kw):
        return usage.meters([self.row(**kw)], NOW)[0]['state']

    def test_states(self):
        self.assertEqual(self.state(), 'current')
        self.assertEqual(self.state(observed_at='2026-12-08T09:00:00+00:00'), 'last_known')
        self.assertEqual(self.state(resets_at='2026-12-08T11:00:00+00:00'), 'awaiting')
        self.assertEqual(self.state(used_percent=None), 'unknown')

    def test_awaiting_never_shows_a_percentage(self):
        out = usage.build([rec(fresh_input=1)], pricing.load_prices(), [self.row(resets_at='2026-12-08T11:00:00+00:00')], now=NOW)
        text = usage.render_text(out, timezone.utc)
        self.assertIn('awaiting a new reading', text)
        self.assertNotIn(' 64%  ', text)  # never as a current value ...
        self.assertIn('last seen 64% on 2026-12-08 (stale)', text)  # ... only as the dated last reading

    def test_awaiting_json_moves_the_old_value_to_last_used(self):
        m = usage.meters([self.row(resets_at='2026-12-08T11:00:00+00:00')], NOW)[0]
        self.assertIsNone(m['used_percent'])
        self.assertIsNone(m['remaining_percent'])
        self.assertEqual(m['last_used_percent'], 64.0)

    def test_window_labels(self):
        self.assertEqual(usage.meters([self.row(minutes=10080)], NOW)[0]['window'], '7d')


class ThreadsAndWindowTests(unittest.TestCase):
    def setUp(self):
        self.table = pricing.load_prices()

    def recs(self):
        a = rec(fresh_input=100, i=1); a.update(session='s1', turn_id='t1')
        b = rec(fresh_input=300, i=2); b.update(session='s2', turn_id='t2', ts='2026-12-08T09:00:00+00:00')
        c = rec(fresh_input=100, i=3); c.update(session='s3', turn_id=None)
        old = rec(fresh_input=999, i=4); old.update(session='s1', turn_id='t1', ts='2026-12-01T09:00:00+00:00')
        return [a, b, c, old]

    def assigned(self, rs):
        return [(r['harness'], r['session'], r['turn_id'], 'own') if r.get('turn_id') else None for r in rs]

    def test_thread_label_column_fits_the_longest_label(self):
        view = {'rows': [dict(unassigned=False, title=None, project='app', harness='claude', session='s-' + 'x' * 70, first_ts='2026-12-01T10:00:00+00:00',
                              total_tokens=5, token_share=0.5, cost=1.0, cost_complete=True, requests=1),
                         dict(unassigned=False, title='short', project='app', harness='claude', session='s2', first_ts='2026-12-01T10:00:00+00:00',
                              total_tokens=5, token_share=0.5, cost=1.0, cost_complete=True, requests=1)], 'hidden': 0, 'hidden_tokens': 0}
        lines = [l for l in usage._threads_text(view, timezone.utc) if l.startswith('  ')]
        self.assertEqual(len({len(l) for l in lines}), 1)  # every row is the same width: the numbers line up

    def test_thread_shares_add_up_with_unassigned_row(self):
        rs = self.recs()[:3]
        out = usage.build(rs, self.table, now=NOW, assigned=self.assigned(rs), top_threads=2)
        view = out['threads']
        self.assertEqual([g['session'] for g in view['rows']], ['s2', 's1'])
        self.assertEqual(view['hidden'], 1)
        self.assertEqual(view['total_threads'], 2)
        full = usage.build(rs, self.table, now=NOW, assigned=self.assigned(rs))['threads']
        self.assertAlmostEqual(sum(g['token_share'] for g in full['rows']), 1.0)
        self.assertTrue(any(g['unassigned'] for g in full['rows']))

    def test_window_counts_only_requests_since_the_window_began(self):
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=10.0,
                   resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:58:00+00:00')  # began 09:00
        out, skipped = usage.scoped_windows(self.recs(), [row], self.table, '5h', NOW, self.assigned)
        self.assertEqual(skipped, [])
        self.assertEqual(out[0]['totals']['total_tokens'], 500)  # a (10:00), b (09:00 inclusive), c; not the week-old request

    def test_codex_window_is_rolling_not_reset_anchored(self):
        row = dict(harness='codex', account=None, plan_type='pro', minutes=300, used_percent=10.0,
                   resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:58:00+00:00')
        r = rec('codex', 'gpt-6-sol', 'openai', i=9, fresh_input=70); r.update(session='c', turn_id='t', ts='2026-12-08T08:00:00+00:00')  # 07:00-12:00 trailing window
        out, _ = usage.scoped_windows([r], [row], self.table, '5h', NOW, self.assigned)
        self.assertEqual(out[0]['totals']['total_tokens'], 70)

    def test_last_known_reading_does_not_scope_a_window(self):
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=10.0,
                   resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T08:00:00+00:00')
        out, skipped = usage.scoped_windows(self.recs(), [row], self.table, '5h', NOW, self.assigned)
        self.assertEqual(out, [])
        self.assertIn('last known', skipped[0]['reason'])

    def test_requested_window_without_a_meter_row_is_reported(self):
        out, skipped = usage.scoped_windows(self.recs(), [], self.table, '5h', NOW, self.assigned, harnesses={'claude', 'pi'})
        self.assertEqual([k['harness'] for k in skipped], ['claude'])
        self.assertIn('no reading', skipped[0]['reason'])

    def test_window_without_a_current_reading_or_with_two_counters_is_skipped(self):
        base = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=10.0,
                    resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:58:00+00:00')
        out, skipped = usage.scoped_windows(self.recs(), [dict(base, resets_at='2026-12-08T11:00:00+00:00')], self.table, '5h', NOW, self.assigned)
        self.assertEqual((out, skipped[0]['harness']), ([], 'claude'))
        out, skipped = usage.scoped_windows(self.recs(), [base, dict(base, account='other')], self.table, '5h', NOW, self.assigned)
        self.assertEqual(out, [])
        self.assertIn('several counters', skipped[0]['reason'])


XJ, LJ = os.path.abspath('/x.jsonl'), os.path.abspath('/local.jsonl')  # absolute on Windows too, where '/x' has no drive


class TitlesTests(unittest.TestCase):
    def thread(self, local=(XJ,), sources=(XJ,), max_turns=15, ctx=None):
        from unittest import mock
        a = rec(fresh_input=100, i=1); a.update(session='s1', turn_id='t1', sources=list(sources))
        b = rec(fresh_input=10, i=2); b.update(session='s1', turn_id='t2', sources=list(sources))
        sub = rec(fresh_input=5000, i=3); sub.update(session='s1', turn_id='t2', thread_kind='subagent', sources=[XJ + '/subagents/a.jsonl'])
        rs = [a, b, sub]
        assigned = [('claude', 's1', 't1', 'own'), ('claude', 's1', 't2', 'own'), ('claude', 's1', 't2', 'own_subagent')]
        calls = []

        def fake(harness, sources, session, turn_id, start=None, end=None, **kw):
            calls.append((turn_id, tuple(sources)))
            if ctx is not None:
                return ctx(turn_id)
            return {'title': 'Fix the bug' if turn_id == 't1' else None, 'outcomes': {'prs': ['created', '240'] if turn_id == 't2' else [], 'commits': ['abc', 'abc2']},
                    'activity': {'edits': 3, 'subagents': 1}, 'inputs': {'count': 1}}
        view = usage.build(rs, pricing.load_prices(), now=NOW, assigned=assigned)['threads']
        with mock.patch('tokenatlas.turn_context.turn_context', fake):
            usage.enrich_threads(view, rs, assigned, frozenset(local), max_turns)
        return view, calls

    def render(self, view):
        return usage.render_text(dict(window=dict(start=None, end=None, now=NOW.isoformat()), meters=[], totals=usage.build([rec(fresh_input=1)], pricing.load_prices(), now=NOW)['totals'],
                                      harnesses=[], models=[], notes=[], threads=view), timezone.utc)

    def test_title_and_sampled_outcomes_are_labelled_as_references(self):
        view, calls = self.thread()
        row = view['rows'][0]
        self.assertEqual(row['title'], 'Fix the bug')
        self.assertEqual(row['made'], dict(pr_refs=['240'], pr_create_commands=1, commit_subjects=2, edits=6, edits_partial=False, subagents=2, lines_added=None, lines_removed=None, lines_partial=True))
        self.assertEqual(sorted(c[0] for c in calls), ['t1', 't2'])
        text = self.render(view)
        self.assertIn('Fix the bug', text)
        self.assertIn('PR refs #240', text)
        self.assertIn('gh pr create run in 1 turn', text)
        self.assertIn('2 commit subjects', text)
        self.assertNotIn('made: PR', text)

    def test_a_source_the_history_did_not_collect_locally_is_never_read(self):
        view, calls = self.thread(local=())
        self.assertEqual(calls, [])
        self.assertIsNone(view['rows'][0]['made'])
        self.assertIn('no readable local log', self.render(view))

    def test_rolled_up_subagent_tokens_rank_the_parent_turn(self):
        view, calls = self.thread(max_turns=1)
        self.assertEqual([c[0] for c in calls], ['t2'], 't2 carries 5010 tokens through its subagent, t1 only 100')
        self.assertEqual(view['rows'][0]['context_turns'], dict(read=1, sampled=1, of=2))
        self.assertIn('in 1 of the 2 turns (the largest)', self.render(view))

    def test_sources_are_collected_from_every_parent_request_of_a_turn(self):
        from unittest import mock
        a = rec(fresh_input=1, i=1); a.update(session='s', turn_id='t', sources=['m-' + '0' * 32 + ':/remote.jsonl'])
        b = rec(fresh_input=1, i=2); b.update(session='s', turn_id='t', sources=[LJ])
        view = usage.build([a, b], pricing.load_prices(), now=NOW, assigned=[('claude', 's', 't', 'own')] * 2)['threads']
        seen = []
        with mock.patch('tokenatlas.turn_context.turn_context', lambda h, src, *a, **k: seen.append(list(src)) or {'title': 'T', 'outcomes': {'prs': [], 'commits': []}, 'activity': {}, 'inputs': {'count': 1}}):
            usage.enrich_threads(view, [a, b], [('claude', 's', 't', 'own')] * 2, frozenset({LJ, '/remote.jsonl'}))
        self.assertEqual(seen, [[LJ]])

    def test_an_empty_context_is_unreadable_not_zero_activity(self):
        empty = {'title': None, 'outcomes': {'prs': [], 'commits': []}, 'activity': {'shell': None, 'edits': None, 'web': None, 'subagents': None},
                 'inputs': {'count': None, 'first': None, 'followups': []}, 'final': None}
        view, _ = self.thread(ctx=lambda t: empty)
        self.assertIsNone(view['rows'][0]['made'])
        self.assertEqual(view['rows'][0]['context_turns']['read'], 0)

    def test_partial_edit_counts_are_marked(self):
        def ctx(t):
            return {'title': None, 'outcomes': {'prs': [], 'commits': []}, 'inputs': {'count': 1},
                    'activity': {'edits': 4 if t == 't1' else None, 'subagents': None}}
        view, _ = self.thread(ctx=ctx)
        self.assertTrue(view['rows'][0]['made']['edits_partial'])
        self.assertIn('≥4 edits', self.render(view))

    def test_window_threads_are_enriched_too(self):
        from unittest import mock
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=10.0,
                   resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:58:00+00:00')
        r = rec(fresh_input=7, i=1); r.update(session='w', turn_id='t')
        seen = []
        out, _ = usage.scoped_windows([r], [row], pricing.load_prices(), '5h', NOW, lambda rs: [('claude', 'w', 't', 'own')] * len(rs),
                                      enrich=lambda view, rs: seen.append((view['rows'][0]['session'], len(rs))))
        self.assertEqual(seen, [('w', 1)])

    def test_parent_sources_come_from_the_whole_history_and_turns_are_read_once(self):
        from unittest import mock
        parent = rec(fresh_input=1, i=1); parent.update(session='s', turn_id='t', sources=[LJ])
        child = rec(fresh_input=9, i=2); child.update(session='s', turn_id='t', thread_kind='subagent', sources=[LJ + '/subagents/a.jsonl'])
        a_all = [('claude', 's', 't', 'own'), ('claude', 's', 't', 'own_subagent')]
        view = usage.build([child], pricing.load_prices(), now=NOW, assigned=a_all[1:])['threads']
        seen, memo = [], {}
        fake = lambda h, src, *a, **k: seen.append(list(src)) or {'title': 'T', 'outcomes': {'prs': [], 'commits': []}, 'activity': {}, 'inputs': {'count': 1}}
        with mock.patch('tokenatlas.turn_context.turn_context', fake):
            for _ in range(2):  # the main table, then a window sampling the same turn
                usage.enrich_threads(view, [child], a_all[1:], frozenset({LJ}), universe=([parent, child], a_all), memo=memo)
        self.assertEqual(seen, [[LJ]])

    def test_label_names_unreadable_turns_among_the_sampled(self):
        view, _ = self.thread(ctx=lambda t: {'title': None, 'outcomes': {'prs': ['1'], 'commits': []}, 'inputs': {'count': 1}, 'activity': {}} if t == 't1' else
                              {'title': None, 'outcomes': {'prs': [], 'commits': []}, 'activity': {'shell': None, 'edits': None, 'web': None, 'subagents': None}, 'inputs': {'count': None}})
        self.assertIn('in 1 readable of the 2 largest turns sampled, of 2', self.render(view))

    def test_unassigned_row_is_left_alone(self):
        view = usage.build([rec(fresh_input=1, i=1)], pricing.load_prices(), now=NOW, assigned=[None])['threads']
        usage.enrich_threads(view, [rec(fresh_input=1, i=1)], [None])
        self.assertNotIn('title', view['rows'][0])

    def test_enrich_threads_falls_back_to_root_session_first_prompt_and_redacts(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'desktop.jsonl'
            rows = [
                {'type': 'user', 'uuid': 't1', 'timestamp': '2026-12-08T10:00:00Z', 'sessionId': 's1',
                 'message': {'role': 'user', 'content': [{'type': 'text', 'text': '<system-reminder>x</system-reminder>Inspect billing sk-abcdefghijklmnop'}]}},
                {'type': 'assistant', 'uuid': 'a1', 'requestId': 'r1', 'timestamp': '2026-12-08T10:00:05Z', 'sessionId': 's1',
                 'message': {'role': 'assistant', 'id': 'm1', 'model': 'claude-opus-4-5', 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 10, 'output_tokens': 5}, 'content': [{'type': 'text', 'text': 'ok'}]}},
                {'type': 'user', 'uuid': 't2', 'timestamp': '2026-12-08T10:05:00Z', 'sessionId': 's1',
                 'message': {'role': 'user', 'content': 'Second big turn'}},
                {'type': 'assistant', 'uuid': 'a2', 'requestId': 'r2', 'timestamp': '2026-12-08T10:05:05Z', 'sessionId': 's1',
                 'message': {'role': 'assistant', 'id': 'm2', 'model': 'claude-opus-4-5', 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 5000, 'output_tokens': 100}, 'content': [{'type': 'text', 'text': 'done'}]}},
            ]
            log.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            r1 = rec(fresh_input=10, i=1); r1.update(session='s1', turn_id='t1', sources=[str(log)])
            r2 = rec(fresh_input=5000, i=2); r2.update(session='s1', turn_id='t2', sources=[str(log)])
            assigned = [('claude', 's1', 't1', 'own'), ('claude', 's1', 't2', 'own')]
            view = usage.build([r1, r2], pricing.load_prices(), now=NOW, assigned=assigned)['threads']
            # max_turns=1 samples only t2, yet title falls back to t1 (the root session's first genuine user prompt)!
            usage.enrich_threads(view, [r1, r2], assigned, frozenset({str(log)}), max_turns=1)
            self.assertEqual(view['rows'][0]['title'], 'Inspect billing [redacted]')
            self.assertEqual(view['rows'][0]['title_source'], 'first_prompt')
            self.assertGreater(view['rows'][0]['context_turns']['read'], 0)

    def test_enrich_threads_falls_back_to_sampled_input_first_when_session_log_absent(self):
        view, _ = self.thread(ctx=lambda t: {
            'title': None, 'title_source': None,
            'outcomes': {'prs': [], 'commits': []},
            'inputs': {'count': 1, 'first': 'Fallback from context input sk-abcdefghijklmnop'},
            'activity': {'shell': 0, 'edits': 0, 'web': 0, 'subagents': 0},
        })
        self.assertEqual(view['rows'][0]['title'], 'Fallback from context input [redacted]')
        self.assertEqual(view['rows'][0]['title_source'], 'first_prompt')



class MadeTextWording(unittest.TestCase):
    def test_singular_plural_and_made_wording(self):
        from tokenatlas.usage import _made_text
        made = dict(pr_refs=[], pr_create_commands=0, commit_subjects=1, edits=2, edits_partial=False, lines_added=None)
        one = _made_text(dict(made=made, context_turns=dict(read=1, sampled=1, of=1)), '')[0]
        many = _made_text(dict(made=made, context_turns=dict(read=3, sampled=3, of=3)), '')[0]
        self.assertIn('made in all 1 turn:', one)
        self.assertIn('made in all 3 turns:', many)
        self.assertNotIn('seen', one + many)


if __name__ == '__main__':
    unittest.main()


def at(day, hour=10, **kw):
    r = rec(**kw)
    r['ts'] = f'{day}T{hour:02d}:00:00+00:00'
    return r


class TrendTests(unittest.TestCase):
    def test_day_buckets_split_by_local_day_and_show_cache_share(self):
        records = [at('2026-12-01', fresh_input=100, cache_read=300, i=1), at('2026-12-01', 12, output=100, i=2), at('2026-12-03', cache_read=50, i=3)]
        view = usage.trend(records, pricing.load_prices(), 'day', timezone.utc)
        self.assertEqual([b['bucket'] for b in view['buckets']], ['2026-12-01', '2026-12-03'])
        first = view['buckets'][0]
        self.assertEqual(first['total_tokens'], 500)
        self.assertAlmostEqual(first['cache_read_share'], 0.6)
        self.assertEqual(first['harnesses'][0]['models'][0]['model'], 'claude-sonnet-5-5')

    def test_local_zone_moves_a_late_request_to_the_next_day(self):
        from zoneinfo import ZoneInfo
        view = usage.trend([at('2026-12-01', 23, fresh_input=1)], pricing.load_prices(), 'day', ZoneInfo('Europe/Stockholm'))
        self.assertEqual(view['buckets'][0]['bucket'], '2026-12-02')

    def test_week_bucket_is_monday(self):
        view = usage.trend([at('2026-12-03', fresh_input=1), at('2026-12-06', fresh_input=1)], pricing.load_prices(), 'week', timezone.utc)
        self.assertEqual([b['bucket'] for b in view['buckets']], ['2026-11-30'])

    def test_unpriced_is_lower_bound_and_synthetic_is_left_out(self):
        s = at('2026-12-01', fresh_input=999, i=9)
        s['id_synthetic'] = True
        view = usage.trend([at('2026-12-01', model='no-such-model-xyz', fresh_input=10, i=1), s], pricing.load_prices(), 'day', timezone.utc)
        b = view['buckets'][0]
        self.assertEqual(b['total_tokens'], 10)
        self.assertIsNone(b['cost'])
        self.assertEqual(view['synthetic_identity_requests'], 1)
        self.assertIn('n/a', '\n'.join(usage.render_trend(view)))

    def test_empty_and_bad_by(self):
        self.assertIn('no requests', usage.render_trend(usage.trend([], pricing.load_prices(), 'day', timezone.utc))[-1])
        with self.assertRaises(ValueError):
            usage.trend([], pricing.load_prices(), 'month', timezone.utc)


class PlanValueTests(unittest.TestCase):
    def test_value_versus_price_break_even_and_partial_month(self):
        table = pricing.load_prices()
        records = [at('2026-11-01', 0, output=1_000_000, i=1), at('2026-12-02', output=1_000_000, i=2)]
        view = usage.plan_value(records, table, {'claude': 1.0}, timezone.utc, None, NOW)
        nov, dec = view['rows']
        self.assertEqual((nov['month'], dec['month']), ('2026-11', '2026-12'))
        self.assertFalse(nov['partial'])
        self.assertTrue(dec['partial'])  # December is still running at NOW
        self.assertTrue(nov['break_even_reached'])
        self.assertEqual(nov['to_break_even'], 0.0)
        self.assertGreater(nov['multiple'], 1)
        big = usage.plan_value(records, table, {'claude': 1e5}, timezone.utc, None, NOW)
        self.assertFalse(big['rows'][0]['break_even_reached'])
        self.assertGreater(big['rows'][0]['to_break_even'], 0)
        self.assertIn('not what you paid', '\n'.join(usage.render_plan_value(view)))

    def test_only_harnesses_with_a_price_and_unpriced_value_is_none(self):
        table = pricing.load_prices()
        view = usage.plan_value([at('2026-12-02', harness='codex', model='gpt-6-sol', provider='openai', output=5), at('2026-12-02', model='no-such-model-xyz', output=5, i=2)],
                                table, {'claude': 20.0}, timezone.utc, None, NOW)
        self.assertEqual([r['harness'] for r in view['rows']], ['claude'])
        self.assertIsNone(view['rows'][0]['value'])
        self.assertIsNone(view['rows'][0]['break_even_reached'])
        self.assertIn('n/a', '\n'.join(usage.render_plan_value(view)))

    def test_no_prices_no_section(self):
        self.assertEqual(usage.render_plan_value(usage.plan_value([at('2026-12-02', output=5)], pricing.load_prices(), {}, timezone.utc)), [])


class PerModelMeterTests(unittest.TestCase):
    def test_codex_per_model_limit_is_its_own_meter(self):
        base = dict(harness='codex', plan_type='pro', minutes=300, used_percent=10.0, resets_at='2026-12-08T15:00:00+00:00', observed_at='2026-12-08T11:55:00+00:00')
        rows = [dict(base, account=None), dict(base, account='codex_bengalfox', used_percent=70.0)]
        out = usage.build([rec('codex', 'gpt-6-sol', 'openai', fresh_input=1)], pricing.load_prices(), rows, now=NOW)
        self.assertEqual([m['used_percent'] for m in out['meters']], [10.0, 70.0])
        text = usage.render_text(out, timezone.utc)
        self.assertIn('codex_bengalfox 5h', text)
        self.assertIn(' 70%', text)


class ReviewFixTests(unittest.TestCase):
    def test_lower_bound_below_price_is_unknown_and_an_upper_bound(self):
        view = usage.plan_value([at('2026-11-10', model='no-such-model-xyz', output=5, i=1), at('2026-11-11', output=10, i=2)], pricing.load_prices(), {'claude': 100.0}, timezone.utc, None, NOW)
        r = view['rows'][0]
        self.assertIsNone(r['break_even_reached'])
        self.assertTrue(r['to_break_even_upper_bound'])
        text = '\n'.join(usage.render_plan_value(view))
        self.assertIn('at most', text)
        self.assertNotIn('at least', text)

    def test_other_providers_are_not_counted_against_the_plan(self):
        view = usage.plan_value([at('2026-11-10', output=1_000_000, i=1), at('2026-11-10', provider='amazon-bedrock', output=1_000_000, i=2)], pricing.load_prices(), {'claude': 1.0}, timezone.utc, None, NOW)
        self.assertEqual(view['excluded_requests'], 1)
        self.assertEqual(view['rows'][0]['requests'], 1)

    def test_first_month_of_collection_is_partial_and_months_filter(self):
        records = [at('2026-10-20', output=5, i=1), at('2026-11-02', output=5, i=2)]
        view = usage.plan_value(records, pricing.load_prices(), {'claude': 5.0}, timezone.utc, None, NOW, months=('2026-11', '2026-11'))
        self.assertEqual([(r['month'], r['partial']) for r in view['rows']], [('2026-11', False)])
        view = usage.plan_value(records, pricing.load_prices(), {'claude': 5.0}, timezone.utc, None, NOW)
        self.assertTrue(view['rows'][0]['partial'])

    @unittest.skipUnless(hasattr(__import__('time'), 'tzset'), 'needs POSIX tzset')
    def test_no_zone_uses_platform_rules_per_date(self):
        import os, time
        old = os.environ.get('TZ')
        os.environ['TZ'] = 'Europe/Stockholm'
        time.tzset()
        try:
            view = usage.trend([at('2026-07-01', 22, fresh_input=1)], pricing.load_prices(), 'day', None)
            self.assertEqual(view['buckets'][0]['bucket'], '2026-07-02')  # CEST, not December's +01:00
        finally:
            if old is None:
                del os.environ['TZ']
            else:
                os.environ['TZ'] = old
            time.tzset()

    def test_trend_marks_cut_buckets_and_bar_never_exceeds_width(self):
        records = [at('2026-12-06', fresh_input=1, cache_write=1, cache_read=13, output=1, i=1), at('2026-12-08', fresh_input=1, i=2)]
        start = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
        view = usage.trend(records, pricing.load_prices(), 'day', timezone.utc, None, start, None, NOW)
        self.assertEqual([b['partial'] for b in view['buckets']], [True, True])  # cut by the range start, and today
        for line in usage.render_trend(view):
            if 'cache read' in line:
                self.assertLessEqual(len(line.split('  ')[-1].split(' cache read')[0]), 24 + 1)

    def test_credits_note_follows_harness_and_keeps_decimals(self):
        c = {'codex': {'balance': 250.75, 'entered_at': '2026-12-01T00:00:00+00:00'}}
        self.assertIn('250.75', '\n'.join(usage.render_credits(c, NOW, timezone.utc)))
        self.assertEqual(usage.render_credits(c, NOW, timezone.utc, 'claude'), [])


class ProvidersAndPartialCostTests(unittest.TestCase):
    def test_providers_breakdown_normalizes_aliases_and_keeps_provenance(self):
        recs = [
            rec('antigravity', 'gemini-4-hydrogen', 'google-ai-plan', i=1, fresh_input=1000, output=100),
            rec('antigravity', 'gemini-4-helium', 'google', i=2, fresh_input=1000, output=100),
            rec('codex', 'gpt-6-sol', 'openai-codex', i=3, fresh_input=500),
            rec('opencode', 'gpt-6-luna', 'oaikey', i=4, fresh_input=500),
            rec('opencode', 'local-qwen', 'homebox', i=5, fresh_input=200),
        ]
        out = usage.build(recs, pricing.load_prices(), now=NOW)
        by_prov = {p['provider']: p for p in out['providers']}
        self.assertEqual(set(by_prov), {'google', 'openai', 'homebox'})
        self.assertEqual(by_prov['google']['raw_providers'], ['google', 'google-ai-plan'])
        self.assertEqual(by_prov['google']['requests'], 2)
        self.assertEqual(by_prov['google']['total_tokens'], 2200)
        self.assertFalse(by_prov['google']['is_local'])
        self.assertEqual(by_prov['openai']['raw_providers'], ['oaikey', 'openai-codex'])
        self.assertEqual(by_prov['openai']['requests'], 2)
        self.assertTrue(by_prov['homebox']['is_local'])
        self.assertEqual(by_prov['homebox']['price_status'], 'local')
        self.assertIsNone(by_prov['homebox']['cost_usd'])
        for p in out['providers']:
            self.assertEqual(p['cost_usd'], p['cost'])
            for key in ('provider', 'is_local', 'raw_providers', 'requests', 'total_tokens', 'token_share',
                        'tokens', 'cost', 'cost_usd', 'cost_share', 'cost_complete', 'price_status',
                        'unpriced_requests', 'incomplete_requests'):
                self.assertIn(key, p)
        text = usage.render_text(out, timezone.utc)
        self.assertIn('Provider', text)
        self.assertIn('google (via google-ai-plan)', text)
        self.assertIn('openai (via oaikey, openai-codex)', text)

    def test_partial_request_known_parts_invariant(self):
        # Claude request without cache_write TTL split is partial: known parts tracked in partial_known_usd.
        partial_rec = rec('claude', 'claude-sonnet-5-5', 'anthropic', i=1, fresh_input=1_000_000, cache_write=1_000_000, output=100_000)
        priced_rec = rec('codex', 'gpt-6-sol', 'openai', i=2, fresh_input=1_000_000)
        out = usage.build([partial_rec, priced_rec], pricing.load_prices(), now=NOW)
        t = out['totals']
        cbc = t['cost_by_class']
        self.assertFalse(cbc['complete'])
        self.assertAlmostEqual(cbc['partial_known_usd'], 3.0)  # 1M*$2 input + 0.1M*$10 output
        self.assertAlmostEqual(sum(cbc['usd'].values()), t['cost'] + cbc['partial_known_usd'])
        self.assertIn('incl. known partial parts', usage.render_text(out, timezone.utc))

    def test_cli_provider_filter_normalizes_aliases(self):
        import contextlib, io, json, tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from tokenatlas.__main__ import main
        from tokenatlas.history import History, _encode, normalize
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'h.sqlite3'
            with History(db) as h:
                for i, (harness, prov, model) in enumerate((
                    ('antigravity', 'google-ai-plan', 'gemini-4-hydrogen'),
                    ('antigravity', 'google', 'gemini-4-helium'),
                    ('codex', 'openai-codex', 'gpt-6-sol'),
                )):
                    item = normalize(SimpleNamespace(
                        harness=harness, provider=prov, model=model, call_id=f'c{i}',
                        session_id=f's{i}', parent_session_id=None, turn_id=f't{i}', turn_confidence='observed',
                        timestamp=NOW.replace(hour=10), effort=None, thread_kind='main', entrypoint=None,
                        origin=None, agent='main', cwd='/work/app', project_id='/work/app', project='/work/app',
                        sources=['/tmp/s.jsonl'], fresh_input=1000, cache_read=0, cache_write=0, output=100,
                        reasoning=0, raw_usage={}, output_final=True, id_synthetic=False,
                        warnings=(), flags=(), tariff=None, quota=None, environment=None,
                        harness_version=None, collector=None, source_type=None,
                    ), 'm-test')
                    h._insert(h.connection, _encode(item))
                h.connection.commit()

            def run_json(*args):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                    code = main(['--db', str(db), *args])
                return code, json.loads(buf.getvalue())

            code, rep = run_json('report', '--provider', 'google')
            self.assertEqual(code, 0)
            self.assertEqual([g['name'] for g in rep['groups']['provider']], ['google'])
            self.assertEqual(rep['groups']['provider'][0]['raw_providers'], ['google', 'google-ai-plan'])
            self.assertEqual(rep['groups']['provider'][0]['observations'], 2)

            code, rep_alias = run_json('report', '--provider', 'google-ai-plan')
            self.assertEqual(code, 0)
            self.assertEqual(rep_alias['groups']['provider'][0]['observations'], 2)

            code, usg = run_json('usage', '--json', '--start', '2026-12-08T00:00:00Z', '--end', '2026-12-09T00:00:00Z', '--provider', 'google')
            self.assertEqual(code, 0)
            self.assertEqual([p['provider'] for p in usg['providers']], ['google'])
            self.assertEqual(usg['providers'][0]['requests'], 2)

            code, top = run_json('top', '--json', '--provider', 'openai')
            self.assertEqual(code, 0)
            self.assertEqual(len(top['prompts']), 1)
            self.assertEqual(top['prompts'][0]['harness'], 'codex')

            code, act = run_json('activity', '--json', '--start', '2026-12-08T00:00:00Z', '--end', '2026-12-09T00:00:00Z', '--provider', 'google-ai-plan')
            self.assertEqual(code, 0)


class StaleMeterPruningTests(unittest.TestCase):
    def test_expired_scopes_older_than_7_days_move_to_stale_meters_when_newer_exists(self):
        rows = [
            dict(harness='codex', account=None, plan_type='legacy', minutes=300, used_percent=50.0,
                 resets_at='2026-11-20T10:00:00+00:00', observed_at='2026-11-20T09:00:00+00:00'),
            dict(harness='codex', account=None, plan_type='recent_expired', minutes=300, used_percent=40.0,
                 resets_at='2026-12-05T10:00:00+00:00', observed_at='2026-12-05T09:00:00+00:00'),
            dict(harness='codex', account=None, plan_type='team', minutes=300, used_percent=20.0,
                 resets_at='2026-12-08T15:00:00+00:00', observed_at='2026-12-08T11:55:00+00:00'),
            # Single expired scope for another harness must remain visible in meters
            dict(harness='claude', account=None, plan_type=None, minutes=10080, used_percent=80.0,
                 resets_at='2026-11-01T00:00:00+00:00', observed_at='2026-10-31T12:00:00+00:00'),
        ]
        out = usage.build([rec(fresh_input=1)], pricing.load_prices(), rows, now=NOW)
        active = {(m['harness'], m['plan_type']) for m in out['meters']}
        stale = {(m['harness'], m['plan_type']) for m in out['stale_meters']}
        self.assertEqual(active, {('codex', 'recent_expired'), ('codex', 'team'), ('claude', None)})
        self.assertEqual(stale, {('codex', 'legacy')})
        text = usage.render_text(out, timezone.utc)
        self.assertIn('1 older expired scope hidden', text)
        self.assertNotIn('legacy', text)


class BenchmarkP2FixTests(unittest.TestCase):
    def test_price_note_separates_local_models_from_unpriced(self):
        note = usage._price_note({
            'price_status': 'partial',
            'requests': 2929,
            'unpriced_requests': 2031,
            'price_status_counts': {'priced': 898, 'local': 2031, 'missing': 0},
        })
        self.assertEqual(note, '2031 local req (no list price)')
        self.assertNotIn('unpriced', note)

        mixed = usage._price_note({
            'price_status': 'partial',
            'requests': 100,
            'unpriced_requests': 50,
            'price_status_counts': {'priced': 50, 'local': 40, 'missing': 10},
        })
        self.assertEqual(mixed, 'unpriced 10/100 req, 40 local')

    def test_antigravity_stale_reset_labeled_stale_in_text(self):
        out = usage.build([rec('antigravity', 'gemini-4-hydrogen', 'google', i=1, fresh_input=100)], pricing.load_prices(), now=NOW)
        out['antigravity_buckets']['5h']['gemini']['latest_reset_at'] = '2026-12-01T12:00:00+00:00'
        out['antigravity_buckets']['5h']['gemini']['anchored_to_reset'] = False
        text = usage.render_text(out, timezone.utc)
        self.assertIn('[stale reset ', text)


class AntigravityScopedWindowTests(unittest.TestCase):
    def test_multi_counter_antigravity_emits_per_bucket_windows_instead_of_skipping(self):
        from datetime import timedelta
        gem = dict(rec('antigravity', 'gemini-4-hydrogen', 'google', i=1, fresh_input=1000), ts=(NOW - timedelta(hours=1)).isoformat())
        tp = dict(rec('antigravity', 'claude-sonnet-5-5', 'anthropic', i=2, fresh_input=500), ts=(NOW - timedelta(hours=2)).isoformat())
        rows = [
            dict(harness='antigravity', account='gemini', plan_type=None, minutes=300, used_percent=40.0,
                 resets_at='2026-12-01T12:00:00+00:00', observed_at='2026-12-01T11:00:00+00:00'),
            dict(harness='antigravity', account='third_party', plan_type=None, minutes=300, used_percent=20.0,
                 resets_at=(NOW + timedelta(hours=2)).isoformat(), observed_at=(NOW - timedelta(minutes=5)).isoformat()),
        ]
        windows, skipped = usage.scoped_windows([gem, tp], rows, pricing.load_prices(), '5h', NOW, lambda rs: [None] * len(rs))
        self.assertEqual(skipped, [])
        self.assertEqual([(w['meter']['harness'], w['bucket']) for w in windows], [
            ('antigravity', 'gemini'),
            ('antigravity', 'third_party'),
        ])
        self.assertEqual(windows[0]['totals']['total_tokens'], 1000)
        self.assertEqual(windows[1]['totals']['total_tokens'], 500)
        rendered = '\n'.join(usage._window_text(w, NOW, timezone.utc)[1] for w in windows)
        self.assertIn('antigravity gemini 5h window', rendered)
        self.assertIn('[stale reset ', rendered)
        self.assertIn('antigravity third_party 5h window', rendered)

    def test_antigravity_with_no_reading_or_activity_is_skipped(self):
        windows, skipped = usage.scoped_windows([], [], pricing.load_prices(), '5h', NOW, lambda rs: [], harnesses=('antigravity',))
        self.assertEqual(windows, [])
        self.assertEqual(skipped, [dict(harness='antigravity', window='5h', reason='no reading or activity for this window')])
