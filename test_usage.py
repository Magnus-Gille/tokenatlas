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

    def test_empty_has_no_division_by_zero(self):
        out = usage.build([], pricing.load_prices(), now=NOW)
        self.assertEqual(out['totals']['total_tokens'], 0)
        self.assertIsNone(out['totals']['token_shares']['output'])
        usage.render_text(out)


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
        self.assertNotIn('64%', text)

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

    def test_window_without_a_current_reading_or_with_two_counters_is_skipped(self):
        base = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=10.0,
                    resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:58:00+00:00')
        out, skipped = usage.scoped_windows(self.recs(), [dict(base, resets_at='2026-12-08T11:00:00+00:00')], self.table, '5h', NOW, self.assigned)
        self.assertEqual((out, skipped[0]['harness']), ([], 'claude'))
        out, skipped = usage.scoped_windows(self.recs(), [base, dict(base, account='other')], self.table, '5h', NOW, self.assigned)
        self.assertEqual(out, [])
        self.assertIn('several counters', skipped[0]['reason'])


if __name__ == '__main__':
    unittest.main()
