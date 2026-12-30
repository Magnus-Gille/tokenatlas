"""Quota budget (issue #93): a manual plan size or calibration readings turn list price into a share of a limit."""
import base64
import contextlib
import gzip
import io
import json
import os
import re
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tokenatlas import budget, pricing, prompts, quota_share, report, why
from tokenatlas.__main__ import main
from tokenatlas.history import History, _encode, normalize

UTC = timezone.utc
TABLE = pricing.load_prices()
NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)
MODEL = 'claude-sonnet-5-5'


def rec(id, when, out=1_000_000, harness='claude', turn=None, session='s1', plan='pro'):
    provider, model = ('anthropic', MODEL) if harness == 'claude' else ('openai', 'gpt-5.5')
    return dict(id=id, ts=when.isoformat(), harness=harness, provider=provider, machine='m', session=session, turn_id=turn or id, thread_kind='main', agent='main',
                model=model, complete=True, id_synthetic=False, effort=None, origin=None, turn_confidence='observed', parent_session=None, project_id=None,
                project_label=None, cwd=None, warnings=[], sources=[], raw_usage={}, tariff=None,
                quota={'limit_id': 'codex', 'plan_type': plan, 'reached': None, 'windows': []} if harness == 'codex' and plan else None,
                tokens=dict(fresh_input=0, cache_read=0, cache_write=0, output=out, reasoning=0))


def cost_of(records):
    return sum(prompts._cost(r, TABLE) for r in records)


def reading(used, cost, taken, minutes=10080, harness='claude'):
    return dict(harness=harness, minutes=minutes, used=used, resets_at=None, taken_at=taken.isoformat(), cost_usd=cost, unpriced_requests=0, approximate=False)


class Compute(unittest.TestCase):
    def test_one_reading_gives_cost_over_used(self):
        got = budget.derive(dict(readings=[reading(0.5, 10.0, NOW)], budgets=[]), NOW)[('claude', 10080, None)]
        self.assertEqual((got['budget_usd'], got['readings'], got['spread'], got['source']), (20.0, 1, [20.0, 20.0], 'readings'))
        self.assertEqual(got['date'], '2026-10-03')

    def test_several_readings_give_median_and_spread(self):
        data = dict(readings=[reading(0.5, 10.0, NOW - timedelta(days=i)) for i in range(1)] + [reading(0.25, 10.0, NOW), reading(0.1, 10.0, NOW - timedelta(days=7))], budgets=[])
        got = budget.derive(data, NOW)[('claude', 10080, None)]
        self.assertEqual((got['budget_usd'], got['spread'], got['readings']), (40.0, [20.0, 100.0], 3))
        self.assertEqual(got['date'], '2026-10-03')  # the latest reading

    def test_windows_and_harnesses_are_kept_apart(self):
        data = dict(readings=[reading(0.5, 10.0, NOW), reading(0.5, 3.0, NOW, minutes=300), reading(0.5, 8.0, NOW, harness='codex')], budgets=[])
        got = budget.derive(data, NOW)
        self.assertEqual({k: v['budget_usd'] for k, v in got.items()}, {('claude', 10080, None): 20.0, ('claude', 300, None): 6.0, ('codex', 10080, None): 16.0})

    def test_manual_budget_wins(self):
        data = dict(readings=[reading(0.5, 10.0, NOW)], budgets=[dict(harness='claude', minutes=10080, budget_usd=900.0, set_at=NOW.isoformat())])
        got = budget.derive(data, NOW)[('claude', 10080, None)]
        self.assertEqual((got['budget_usd'], got['source'], got['spread'], got['readings']), (900.0, 'manual', None, 0))

    def test_readings_expire_after_n_windows(self):
        old = reading(0.5, 10.0, NOW - timedelta(weeks=9))
        data = dict(readings=[old, reading(0.25, 10.0, NOW - timedelta(weeks=7))], budgets=[])
        self.assertEqual(budget.derive(data, NOW)[('claude', 10080, None)]['readings'], 1)
        self.assertEqual(budget.derive(data, NOW, keep=10)[('claude', 10080, None)]['readings'], 2)
        self.assertEqual(budget.derive(data, NOW, keep=1), {})
        five = dict(readings=[reading(0.5, 3.0, NOW - timedelta(hours=41), minutes=300)], budgets=[])
        self.assertEqual(budget.derive(five, NOW), {})  # 8 x 5 h = 40 h

    def test_malformed_readings_are_ignored(self):
        data = dict(readings=[dict(harness='claude'), reading(0, 10.0, NOW), reading(0.5, 0, NOW), reading(0.5, 10.0, NOW)], budgets=[dict(harness='x')])
        self.assertEqual(budget.derive(data, NOW)[('claude', 10080, None)]['readings'], 1)


class Reading(unittest.TestCase):
    def setUp(self):
        self.records = [rec('a', datetime(2026, 10, 1, 10, tzinfo=UTC)), rec('b', datetime(2026, 10, 2, 9, tzinfo=UTC), out=2_000_000),
                        rec('before', datetime(2026, 9, 1, tzinfo=UTC)), rec('x', datetime(2026, 10, 2, 9, tzinfo=UTC), harness='codex')]

    def make(self, **kw):
        args = dict(harness='claude', window='7d', used='52%', resets='2026-10-08T09:00:00+00:00', at='2026-10-03T12:00:00+00:00')
        args.update(kw)
        return budget.make_reading(self.records, TABLE, now=NOW, **args)

    def test_cost_is_the_harness_in_reset_minus_window_to_taken(self):
        r = self.make()
        self.assertEqual(r['cost_usd'], cost_of(self.records[:2]))
        self.assertEqual((r['used'], r['minutes'], r['approximate'], r['resets_at']), (0.52, 10080, False, '2026-10-08T09:00:00+00:00'))
        self.assertGreater(cost_of(self.records[:2]), 0)

    def test_without_resets_the_last_window_is_used_and_marked_approximate(self):
        r = self.make(resets=None, at='2026-10-03T12:00:00+00:00')
        self.assertTrue(r['approximate'])
        self.assertIsNone(r['resets_at'])
        self.assertEqual(r['cost_usd'], cost_of(self.records[:2]))
        self.assertEqual(self.make(resets=None, at='2026-10-02T08:00:00+00:00')['cost_usd'], cost_of(self.records[:1]))

    def test_codex_windows_are_trailing_whatever_resets_says(self):
        early = rec('early', datetime(2026, 10, 1, 9, tzinfo=UTC), harness='codex')  # before resets - 7d (2026-10-01T10:00) but inside [reading - 7d, reading]
        late = rec('late', datetime(2026, 10, 2, 9, tzinfo=UTC), harness='codex')
        records = [early, late]
        kw = dict(harness='codex', window='7d', used='50%', at='2026-10-03T12:00:00+00:00')
        with_resets = budget.make_reading(records, TABLE, resets='2026-10-08T10:00:00+00:00', now=NOW, **kw)
        without = budget.make_reading(records, TABLE, now=NOW, **kw)
        self.assertEqual(with_resets['cost_usd'], cost_of(records))
        self.assertEqual(without['cost_usd'], cost_of(records))
        self.assertFalse(without['approximate'])  # a trailing window is exact for Codex
        claude = [dict(early, harness='claude', provider='anthropic', model=MODEL), dict(late, harness='claude', provider='anthropic', model=MODEL)]
        fixed = budget.make_reading(claude, TABLE, now=NOW, **dict(kw, harness='claude'), resets='2026-10-08T10:00:00+00:00')
        self.assertEqual(fixed['cost_usd'], cost_of(claude[1:]))  # Claude keeps [resets - window, reading]
        with self.assertRaisesRegex(ValueError, 'not after the reading'):
            budget.make_reading(records, TABLE, resets='2026-10-03T11:00:00+00:00', now=NOW, **kw)

    def test_only_the_subscription_provider_counts(self):
        mine = rec('mine', datetime(2026, 10, 2, 9, tzinfo=UTC), harness='codex')
        other = dict(rec('other', datetime(2026, 10, 2, 9, tzinfo=UTC), out=9_000_000, harness='codex'), provider='openrouter')
        start, end = datetime(2026, 10, 1, tzinfo=UTC), NOW
        self.assertEqual(budget.cost_seen([mine, other], TABLE, 'codex', start, end, 'pro')[0], cost_of([mine]))
        alias = dict(TABLE, provider_aliases={'chatgpt': 'openai'})
        self.assertEqual(budget.cost_seen([dict(mine, provider='chatgpt')], alias, 'codex', start, end, 'pro')[0], cost_of([mine]))
        records = [mine, other]
        assigned = [('codex', r['session'], r['turn_id'], 'own') for r in records]
        got = budget.turn_costs(records, assigned, lambda r: prompts._cost(r, TABLE), TABLE)
        self.assertEqual(list(got), [('codex', 's1', 'mine')])  # the other-provider turn has no entry, so no calibrated share

    def test_a_tiny_cost_is_stored_at_full_precision(self):
        tiny = [rec('t', datetime(2026, 10, 2, 9, tzinfo=UTC), out=3)]  # well under $0.00005
        r = budget.make_reading(tiny, TABLE, 'claude', '7d', '50%', '2026-10-08T09:00:00+00:00', '2026-10-03T12:00:00+00:00', NOW)
        self.assertEqual(r['cost_usd'], cost_of(tiny))
        self.assertTrue(0 < r['cost_usd'] < 0.00005)
        self.assertTrue(budget._valid(r))
        self.assertGreater(budget.derive(dict(readings=[r], budgets=[]), NOW)[('claude', 10080, None)]['budget_usd'], 0)

    def test_ambiguous_requests_are_left_out_of_the_cost_seen(self):
        mixed = self.records[:1] + [dict(rec('syn', datetime(2026, 10, 2, 9, tzinfo=UTC), out=5_000_000), id_synthetic=True)]
        self.assertEqual(budget.cost_seen(mixed, TABLE, 'claude', datetime(2026, 10, 1, tzinfo=UTC), NOW)[0], cost_of(self.records[:1]))

    def test_percent_forms(self):
        self.assertEqual(budget.parse_used('52%'), 0.52)
        self.assertEqual(budget.parse_used('52'), 0.52)
        self.assertEqual(budget.parse_used('100%'), 1.0)
        self.assertEqual(budget.parse_used('0,5%'), 0.005)

    def test_invalid_inputs_are_rejected_with_a_reason(self):
        for kw, text in ((dict(used='0%'), 'above 0%'), (dict(used='101%'), 'at most 100%'), (dict(used='-3'), 'not a percentage'), (dict(used='half'), 'not a percentage'),
                         (dict(resets='next friday'), 'not a time'), (dict(at='yesterday'), 'not a time'), (dict(resets='2026-10-03T11:00:00+00:00'), 'not after the reading'),
                         (dict(resets='2026-10-20T11:00:00+00:00'), 'more than a 7d'), (dict(window='30d'), 'must be one of'), (dict(harness='pi'), 'must be one of')):
            with self.assertRaisesRegex(ValueError, text):
                self.make(**kw)

    def test_a_window_with_no_cost_seen_is_rejected_and_explained(self):
        with self.assertRaisesRegex(ValueError, 'saw no priced codex pro-plan usage.*quota set'):
            budget.make_reading([rec('a', datetime(2026, 1, 1, tzinfo=UTC), harness='codex')], TABLE, 'codex', '7d', '40%', '2026-10-08T09:00:00+00:00', '2026-10-03T12:00:00+00:00', NOW)

    def test_naive_times_are_machine_local(self):
        self.assertEqual(budget.parse_time('2026-10-09 21:00', 'x'), datetime(2026, 10, 9, 21).astimezone().astimezone(UTC))
        self.assertEqual(budget.parse_time('2026-10-09T21:00Z', 'x'), datetime(2026, 10, 9, 21, tzinfo=UTC))


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state' / budget.FILE

    def test_file_is_private_and_written_atomically(self):
        budget.set_budget(self.path, 'claude', '7d', 900, NOW)
        if os.name != 'nt':  # Windows has no POSIX permission bits
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), [budget.FILE])
        before = self.path.read_text()
        with patch('tokenatlas.budget.os.replace', side_effect=OSError('boom')):
            with self.assertRaises(OSError):
                budget.set_budget(self.path, 'claude', '7d', 1, NOW)
        self.assertEqual(self.path.read_text(), before)  # the old file is intact
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), [budget.FILE])  # no temporary file left

    def test_an_identical_retry_replaces_the_reading(self):
        budget.add_reading(self.path, reading(0.5, 10.0, NOW))
        budget.add_reading(self.path, reading(0.25, 10.0, NOW - timedelta(days=1)))
        before = budget.derive(budget.load(self.path), NOW)[('claude', 10080, None)]
        budget.add_reading(self.path, reading(0.5, 10.0, NOW))  # the same harness, window and time
        data = budget.load(self.path)
        self.assertEqual(len(data['readings']), 2)
        after = budget.derive(data, NOW)[('claude', 10080, None)]
        self.assertEqual((after['budget_usd'], after['readings'], after['spread']), (before['budget_usd'], 2, before['spread']))
        budget.add_reading(self.path, reading(0.4, 10.0, NOW))  # a corrected value for the same reading wins
        self.assertEqual(sorted(x['used'] for x in budget.load(self.path)['readings']), [0.25, 0.4])

    def test_a_damaged_file_warns_on_stderr_but_a_missing_one_is_quiet(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(budget.load_derived(self.path), {})  # no file: quiet
        self.assertEqual(err.getvalue(), '')
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{not json')
        with contextlib.redirect_stderr(err):
            self.assertEqual(budget.load_derived(self.path), {})
        self.assertRegex(err.getvalue(), r'^usage: warning: cannot read .*quota-budget\.json')

    def test_set_replaces_and_forget_filters(self):
        budget.set_budget(self.path, 'claude', '7d', 900, NOW)
        budget.set_budget(self.path, 'claude', '7d', 800, NOW)
        budget.set_budget(self.path, 'codex', '5h', 20, NOW)
        budget.add_reading(self.path, reading(0.5, 10.0, NOW))
        self.assertEqual(len(budget.load(self.path)['budgets']), 2)
        self.assertEqual(budget.forget(self.path, 'claude', '7d'), 2)
        self.assertEqual((len(budget.load(self.path)['budgets']), len(budget.load(self.path)['readings'])), (1, 0))
        self.assertEqual(budget.forget(self.path), 1)
        self.assertEqual(budget.forget(self.path), 0)

    def test_invalid_budgets_are_rejected_and_a_damaged_file_is_an_error(self):
        for bad in (0, -5, float('nan'), float('inf')):
            with self.assertRaisesRegex(ValueError, 'positive'):
                budget.set_budget(self.path, 'claude', '7d', bad)
        self.assertFalse(self.path.exists())
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{not json')
        with self.assertRaisesRegex(ValueError, 'cannot read'):
            budget.load(self.path)
        self.assertEqual(budget.load_derived(self.path), {})


class Marking(unittest.TestCase):
    derived = {('claude', 10080, None): dict(budget_usd=100.0, source='readings', readings=3, spread=[80.0, 130.0], date='2026-10-03')}

    def item(self, share=None, harness='claude', turn='t'):
        return dict(harness=harness, session='s', turn_id=turn, quota_share=share)

    def test_calibrated_only_without_an_observed_or_estimated_share(self):
        observed = dict(window_minutes=10080, delta_percent=3, label='observed', before=1, after=4, shared_with=0)
        estimate = dict(observed, label='estimate', delta_percent=2.5)
        unknown = dict(observed, label='unknown', delta_percent=None)
        costs = {('claude', 's', 't'): (4.0, False), ('pi', 's', 't'): (4.0, False)}
        items = budget.mark_turns([self.item(), self.item(observed), self.item(estimate), self.item(unknown), self.item(turn='none'), self.item(harness='pi')], self.derived, costs)
        self.assertEqual([i['quota_share'] and i['quota_share']['label'] for i in items], ['calibrated', 'observed', 'estimate', 'calibrated', None, None])
        got = items[0]['quota_share']
        self.assertEqual((got['delta_percent'], got['window_minutes'], got['lower_bound']), (4.0, 10080, False))
        self.assertEqual(got['calibration'], dict(budget_usd=100.0, readings=3, spread=[80.0, 130.0], date='2026-10-03', source='readings'))
        self.assertEqual(items[2]['quota_share']['delta_percent'], 2.5)

    def test_without_a_budget_nothing_changes(self):
        self.assertEqual(budget.mark_turns([self.item()], {}, {('claude', 's', 't'): (4.0, False)}), [self.item()])

    def test_the_weekly_budget_is_preferred_and_the_five_hour_one_is_the_fallback(self):
        both = {**self.derived, ('claude', 300, None): dict(budget_usd=20.0, source='manual', readings=0, spread=None, date='2026-10-01')}
        self.assertEqual(budget.share(both, 'claude', 4.0)['window_minutes'], 10080)
        five = {k: v for k, v in both.items() if k[1] == 300}
        got = budget.share(five, 'claude', 4.0)
        self.assertEqual((got['window_minutes'], got['delta_percent'], got['calibration']['source']), (300, 20.0, 'manual'))

    def test_text_in_top(self):
        item = budget.share(self.derived, 'claude', 4.0)
        self.assertEqual(quota_share.line(item, 'claude'), '≈4% of your weekly Claude limit (your calibration, 2026-10-03)')
        self.assertEqual(quota_share.line(budget.share(self.derived, 'claude', 0.2), 'claude'), '< 1% of your weekly Claude limit (your calibration, 2026-10-03)')
        self.assertEqual(quota_share.line(dict(item, label='observed', delta_percent=3), 'claude'), '~3% of weekly Claude limit')

    def test_a_lower_bound_is_a_floor_and_never_under_1_percent(self):
        floor = quota_share.line(budget.share(self.derived, 'claude', 3.9, True), 'claude')
        self.assertEqual(floor, '≥3% of your weekly Claude limit (your calibration, 2026-10-03)')
        unknown = quota_share.line(budget.share(self.derived, 'claude', 0.2, True), 'claude')
        self.assertTrue(unknown.startswith('share of your weekly Claude limit: unknown'), unknown)
        self.assertNotIn('< 1%', unknown)
        self.assertTrue(budget.share(self.derived, 'claude', 0.2, True)['lower_bound'])

    def test_boundaries_use_full_precision(self):
        derived = {('claude', 10080, None): dict(budget_usd=1000.0, source='manual', readings=0, spread=None, date='2026-10-03')}
        near1, near4 = budget.share(derived, 'claude', 9.96, True), budget.share(derived, 'claude', 39.99, True)  # 0.996% and 3.999%
        self.assertEqual((near1['delta_percent'], near4['delta_percent']), (0.99, 3.99))  # a floor is never rounded up
        self.assertTrue(quota_share.line(near1, 'claude').startswith('share of your weekly Claude limit: unknown'))
        self.assertTrue(quota_share.line(near4, 'claude').startswith('≥3% of your weekly'))
        exact = budget.share(derived, 'claude', 4.999, False)  # 0.4999%: rounds to 0, which is '< 1%'
        self.assertEqual(exact['delta_percent'], 0.5)
        self.assertTrue(quota_share.line(exact, 'claude').startswith('< 1% of'))
        self.assertTrue(quota_share.line(budget.share(derived, 'claude', 9.96, False), 'claude').startswith('≈1% of'))

    def test_turn_costs_identified_only_and_flags_what_is_missing(self):
        def a(r):
            return ('claude', r['session'], r['turn_id'], 'own')
        t = datetime(2026, 10, 2, tzinfo=UTC)
        ok = rec('ok', t, turn='one')
        syn = dict(rec('syn', t, out=9_000_000, turn='syn'), id_synthetic=True)
        mixed = [rec('m1', t, turn='mix'), dict(rec('m2', t, out=9_000_000, turn='mix'), id_synthetic=True)]
        unpriced = rec('u', t, turn='unp')
        unpriced['model'] = 'no-such-model'
        incomplete = dict(rec('i', t, turn='inc'), complete=False)
        records = [ok, syn, *mixed, unpriced, incomplete]
        got = budget.turn_costs(records, [a(r) for r in records], lambda r: prompts._cost(r, TABLE))
        one = cost_of([ok])
        self.assertEqual(got[('claude', 's1', 'one')], (one, False, None))
        self.assertEqual(got[('claude', 's1', 'syn')], (0.0, True, None))
        self.assertEqual(got[('claude', 's1', 'mix')], (one, True, None))
        self.assertEqual(got[('claude', 's1', 'unp')], (0.0, True, None))
        self.assertEqual(got[('claude', 's1', 'inc')], (one, True, None))


class Plans(unittest.TestCase):
    T = datetime(2026, 10, 2, 9, tzinfo=UTC)
    kw = dict(harness='codex', window='7d', used='50%', at='2026-10-03T12:00:00+00:00')

    def make(self, records, **extra):
        return budget.make_reading(records, TABLE, now=NOW, **{**self.kw, **extra})

    def test_cost_seen_counts_only_the_readings_plan_and_counts_unknown_plan_requests(self):
        pro, team = rec('pro', self.T, harness='codex', plan='pro'), rec('team', self.T, out=9_000_000, harness='codex', plan='team')
        none = rec('none', self.T, out=5_000_000, harness='codex', plan=None)  # no quota snapshot: plan unknown
        start = self.T - timedelta(days=1)
        self.assertEqual(budget.cost_seen([pro, team, none], TABLE, 'codex', start, NOW, 'pro'), (cost_of([pro]), 0, 1))
        self.assertEqual(budget.cost_seen([pro, team, none], TABLE, 'codex', start, NOW, 'team'), (cost_of([team]), 0, 1))
        self.assertEqual(self.make([pro, team, none], plan='Team')['cost_usd'], cost_of([team]))  # --plan, case-insensitive
        self.assertEqual(self.make([pro, team, none], plan='team')['excluded_requests'], 1)

    def test_the_plan_defaults_to_the_one_in_the_window_else_the_latest_and_several_is_an_error(self):
        pro, team = rec('pro', self.T, harness='codex', plan='pro'), rec('team', self.T + timedelta(hours=1), harness='codex', plan='team')
        self.assertEqual(self.make([pro])['plan'], 'pro')
        with self.assertRaisesRegex(ValueError, 'several Codex plans.*pro, team.*--plan'):
            self.make([pro, team])
        self.assertEqual(self.make([pro, team], plan='pro')['cost_usd'], cost_of([pro]))
        old = rec('old', datetime(2026, 8, 1, tzinfo=UTC), harness='codex', plan='plus')  # outside the window: the latest known plan is the default, but no cost
        with self.assertRaisesRegex(ValueError, 'saw no priced codex plus-plan usage'):
            self.make([old])
        with self.assertRaisesRegex(ValueError, 'no Codex plan is known'):
            self.make([])
        with self.assertRaisesRegex(ValueError, '--plan is only for Codex'):
            budget.make_reading([rec('a', self.T)], TABLE, 'claude', '7d', '50%', plan='pro', at='2026-10-03T12:00:00+00:00', now=NOW)
        self.assertIsNone(budget.make_reading([rec('a', self.T)], TABLE, 'claude', '7d', '50%', at='2026-10-03T12:00:00+00:00', now=NOW)['plan'])

    def test_budgets_and_readings_are_kept_per_plan(self):
        data = dict(readings=[dict(reading(0.5, 10.0, NOW, harness='codex'), plan='pro'), dict(reading(0.5, 40.0, NOW, harness='codex'), plan='team')],
                    budgets=[dict(harness='codex', minutes=10080, plan=None, budget_usd=500.0, set_at=NOW.isoformat())])
        got = budget.derive(data, NOW)
        self.assertEqual({k: v['budget_usd'] for k, v in got.items()}, {('codex', 10080, 'pro'): 20.0, ('codex', 10080, 'team'): 80.0, ('codex', 10080, None): 500.0})
        self.assertEqual(budget.share(got, 'codex', 10.0, False, 'pro')['calibration']['budget_usd'], 20.0)
        self.assertEqual(budget.share(got, 'codex', 10.0, False, 'plus')['calibration']['budget_usd'], 500.0)  # a plan without its own falls back to the plan-less manual budget
        self.assertIsNone(budget.share({k: v for k, v in got.items() if k[2]}, 'codex', 10.0, False, 'plus'))
        self.assertIsNone(budget.share(got, 'codex', 10.0, False, budget.MIXED))
        self.assertEqual(sorted(b['plan'] or '' for b in budget.public(got)), ['', 'pro', 'team'])

    def test_a_manual_plan_budget_is_stored_per_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / budget.FILE
            budget.set_budget(path, 'codex', '7d', 100, NOW, 'Pro')
            budget.set_budget(path, 'codex', '7d', 200, NOW, 'team')
            budget.set_budget(path, 'codex', '7d', 300, NOW, 'pro')  # replaces the first
            self.assertEqual(sorted((b['plan'], b['budget_usd']) for b in budget.load(path)['budgets']), [('pro', 300.0), ('team', 200.0)])
            with self.assertRaisesRegex(ValueError, '--plan is only for Codex'):
                budget.set_budget(path, 'claude', '7d', 100, NOW, 'pro')

    def test_turn_costs_scope_turns_by_plan(self):
        pro, team = rec('p', self.T, harness='codex', plan='pro', turn='tp'), rec('t', self.T, harness='codex', plan='team', turn='tt')
        mixed = [rec('m1', self.T, harness='codex', plan='pro', turn='tm'), rec('m2', self.T, harness='codex', plan='team', turn='tm')]
        unknown = rec('u', self.T, harness='codex', plan=None, turn='tu')
        partly = [rec('q1', self.T, harness='codex', plan='pro', turn='tq'), rec('q2', self.T, harness='codex', plan=None, turn='tq')]
        records = [pro, team, *mixed, unknown, *partly]
        got = budget.turn_costs(records, [('codex', r['session'], r['turn_id'], 'own') for r in records], lambda r: prompts._cost(r, TABLE), TABLE)
        one = cost_of([pro])
        self.assertEqual(got[('codex', 's1', 'tp')], (one, False, 'pro'))
        self.assertEqual(got[('codex', 's1', 'tt')], (one, False, 'team'))
        self.assertEqual(got[('codex', 's1', 'tm')][1:], (True, budget.MIXED))
        self.assertEqual(got[('codex', 's1', 'tu')], (0.0, True, None))  # excluded and counted: a floor of nothing
        self.assertEqual(got[('codex', 's1', 'tq')], (one, True, 'pro'))


class Accounts(unittest.TestCase):
    """Two accounts on one plan share limit id, plan and reset time; their counters interleave (quota_share._split_counters)."""
    RESETS = '2026-10-09T09:00:00+00:00'

    def cx(self, id, minute, session, percent, plan='pro', turn=None):
        r = rec(id, datetime(2026, 10, 2, 9, minute, tzinfo=UTC), harness='codex', plan=plan, session=session, turn=turn)
        r['quota'] = {'limit_id': 'codex', 'plan_type': plan, 'reached': None, 'windows': [{'slot': 'secondary', 'minutes': 10080, 'used_percent': float(percent), 'resets_at': self.RESETS}]}
        return r

    def two_accounts(self):
        levels = [('a', 60), ('b', 99), ('a', 61), ('b', 98), ('a', 62), ('b', 99), ('a', 63), ('b', 98)]
        return [self.cx(f'r{i}', i, session, pct, turn=f't_{session}{i}') for i, (session, pct) in enumerate(levels)]

    def one_account(self):
        return [self.cx(f'r{i}', i, 'a' if i % 2 else 'b', 60 + i // 2) for i in range(8)]

    kw = dict(harness='codex', window='7d', used='50%', at='2026-10-03T12:00:00+00:00')

    def test_two_accounts_on_one_plan_are_detected_and_calibration_is_rejected(self):
        records = self.two_accounts()
        self.assertEqual(budget.multi_counter_plans(records), {'pro'})
        with self.assertRaisesRegex(ValueError, 'more than one codex account on the pro plan.*single account.*quota set.*--plan pro'):
            budget.make_reading(records, TABLE, now=NOW, **self.kw)
        self.assertEqual(budget.multi_counter_plans(records, datetime(2026, 10, 2, 10, tzinfo=UTC), NOW), frozenset())  # outside the window nothing conflicts

    def test_one_account_and_other_plans_are_not_affected(self):
        self.assertEqual(budget.multi_counter_plans(self.one_account()), frozenset())
        self.assertEqual(budget.make_reading(self.one_account(), TABLE, now=NOW, **self.kw)['plan'], 'pro')
        other = self.two_accounts() + [self.cx('t', 30, 'c', 5, plan='team')]
        self.assertEqual(budget.multi_counter_plans(other), {'pro'})
        self.assertEqual(budget.make_reading(other, TABLE, now=NOW, plan='team', **self.kw)['plan'], 'team')

    def test_turns_on_a_multi_account_plan_get_no_calibrated_share(self):
        records = self.two_accounts() + [self.cx('t', 30, 'c', 5, plan='team', turn='team-turn')]
        assigned = [('codex', r['session'], r['turn_id'], 'own') for r in records]
        got = budget.turn_costs(records, assigned, lambda r: prompts._cost(r, TABLE), TABLE)
        derived = {('codex', 10080, 'pro'): dict(budget_usd=100.0, source='manual', readings=0, spread=None, date='2026-10-03'),
                   ('codex', 10080, 'team'): dict(budget_usd=100.0, source='manual', readings=0, spread=None, date='2026-10-03')}
        items = [dict(harness='codex', session=k[1], turn_id=k[2], quota_share=None) for k in got]
        budget.mark_turns(items, derived, got)
        shares = {i['turn_id']: i['quota_share'] for i in items}
        self.assertEqual(shares['team-turn']['label'], 'calibrated')
        self.assertEqual([v for k, v in shares.items() if k != 'team-turn' and v is not None], [])


class Malformed(unittest.TestCase):
    def test_malformed_entries_are_skipped_and_counted(self):
        good = reading(0.5, 10.0, NOW)
        data = dict(readings=[good, 'x', None, dict(good, taken_at=None), dict(good, used=float('nan')), dict(good, cost_usd='9'), dict(good, used=True)],
                    budgets=[dict(harness='claude', minutes=300, budget_usd=5.0, set_at=None), dict(harness='claude', minutes=10080, budget_usd=True, set_at=NOW.isoformat()),
                             'y', dict(harness='codex', minutes=10080, budget_usd=7.0, set_at=NOW.isoformat())])
        got = budget.derive(data, NOW)
        self.assertEqual(sorted(got), [('claude', 10080, None), ('codex', 10080, None)])
        self.assertEqual(got[('claude', 10080, None)]['source'], 'readings')
        self.assertEqual(budget.invalid_entries(data), 9)

    def test_timezone_naive_stored_times_are_invalid_not_a_crash(self):
        good = reading(0.5, 10.0, NOW)
        naive = '2026-10-03T12:00:00'
        data = dict(readings=[good, dict(good, taken_at=naive), dict(good, resets_at=naive), dict(good, resets_at=None), dict(good, resets_at='2026-10-08T09:00:00+00:00')],
                    budgets=[dict(harness='claude', minutes=300, budget_usd=5.0, set_at=naive), dict(harness='codex', minutes=300, budget_usd=5.0, set_at=NOW.isoformat())])
        got = budget.derive(data, NOW)
        self.assertEqual(got[('claude', 10080, None)]['readings'], 3)
        self.assertNotIn(('claude', 300, None), got)
        self.assertEqual(budget.invalid_entries(data), 3)

    def test_set_and_calibrate_survive_a_malformed_file_and_drop_non_dicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / budget.FILE
            path.write_text(json.dumps(dict(readings=['x', None, dict(reading(0.5, 10.0, NOW))], budgets=['y', None, dict(harness='codex', minutes=300, budget_usd=5.0, set_at=NOW.isoformat())])))
            budget.set_budget(path, 'claude', '7d', 900, NOW)
            data = budget.load(path)
            self.assertEqual((len(data['readings']), len(data['budgets'])), (1, 2))
            self.assertEqual(budget.invalid_entries(data), 0)
            path.write_text(json.dumps(dict(readings=['x'], budgets=[None])))
            budget.add_reading(path, reading(0.5, 10.0, NOW))
            self.assertEqual((len(budget.load(path)['readings']), len(budget.load(path)['budgets'])), (1, 0))
            path.write_text(json.dumps(dict(readings=['x', reading(0.5, 10.0, NOW)], budgets=[None])))
            self.assertEqual(budget.forget(path, 'claude', '7d'), 3)  # the reading, plus the two malformed entries

    def test_show_warns_and_does_not_crash_and_forget_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / budget.FILE
            path.write_text(json.dumps(dict(readings=['x'], budgets=[dict(harness='claude', minutes=10080, budget_usd=9.0, set_at=None)])))
            args = lambda **kw: type('A', (), {**dict(quota='show', json=False, keep=8), **kw})()
            lines = []
            budget.run(args(), Path(tmp) / 'h.sqlite3', None, None, lines.append)
            self.assertIn('warning: 2 malformed entries', lines[0])
            lines.clear()
            budget.run(args(json=True), Path(tmp) / 'h.sqlite3', None, None, lines.append)
            self.assertEqual(json.loads(lines[0])['invalid_entries'], 2)
            self.assertEqual(budget.forget(path, 'claude'), 2)  # the malformed budget and the non-dict reading


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'h.sqlite3'
        with History(self.db) as h:
            for i, (day, out) in enumerate(((1, 1_000_000), (2, 2_000_000))):
                r = why.AttributionRecord(harness='claude', provider='anthropic', timestamp=datetime(2026, 10, day, 9, tzinfo=UTC), session_id='s1', call_id=f'c{i}', model=MODEL,
                                          effort=None, project='app', entrypoint='cli', thread_kind='main', agent='main', fresh_input=0, cache_read=0, cache_write=0, output=out,
                                          reasoning=0, turn_id=f't{i}', turn_confidence='derived', raw_usage={'input_tokens': 0, 'output_tokens': out, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0})
                h._insert(h.connection, _encode(normalize(r, 'm')))
            h.connection.commit()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.dict(os.environ, {'XDG_STATE_HOME': str(Path(self.tmp.name) / 'xdg')}):
            try:
                code = main(['--db', str(self.db), *args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def calibrate(self, used='50%', at='2026-10-03T12:00:00+00:00'):
        return self.run_cli('quota', 'calibrate', '--harness', 'claude', '--window', '7d', '--used', used, '--resets', '2026-10-08T09:00:00+00:00', '--at', at)

    def test_calibrate_show_forget_round_trip(self):
        with History(self.db) as h:
            spend = cost_of(h.records())
        code, out, _ = self.calibrate()
        self.assertEqual(code, 0, out)
        self.assertIn('not an exact limit', out)
        path = budget.path_for(self.db)
        if os.name != 'nt':  # Windows has no POSIX permission bits
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.parent, self.db.parent)
        code, out, _ = self.run_cli('quota', 'show', '--json', '--keep', '1000')
        shown = json.loads(out)
        self.assertEqual(shown['derived'][0]['budget_usd'], round(spend, 4) / 0.5)
        self.assertEqual((shown['derived'][0]['readings'], len(shown['readings'])), (1, 1))
        self.assertIn('median of 1 reading', self.run_cli('quota', 'show', '--keep', '1000')[1])
        self.assertEqual(self.run_cli('quota', 'forget', '--harness', 'claude')[0], 0)
        self.assertEqual(json.loads(self.run_cli('quota', 'show', '--json')[1])['derived'], [])

    def test_bad_input_exits_2_with_the_reason(self):
        for used, text in (('0%', 'above 0%'), ('130%', 'at most 100%')):
            code, _, err = self.calibrate(used=used)
            self.assertEqual(code, 2)
            self.assertIn(text, err)
        code, _, err = self.calibrate(at='tomorrowish')
        self.assertEqual((code, 'not a time' in err), (2, True))
        code, _, err = self.run_cli('quota', 'calibrate', '--harness', 'codex', '--window', '5h', '--used', '10%')
        self.assertEqual((code, 'no Codex plan is known' in err), (2, True))
        self.assertFalse(budget.path_for(self.db).exists())

    def test_top_json_shows_a_calibrated_share_only_with_a_budget(self):
        top = lambda: json.loads(self.run_cli('top', '--json', '--limit', '5')[1])['prompts']
        self.assertEqual([p['quota_share'] for p in top()], [None, None])
        self.assertNotIn('≈', self.run_cli('top')[1])
        self.assertEqual(self.run_cli('quota', 'set', '--harness', 'claude', '--window', '7d', '--budget-usd', '100')[0], 0)
        shares = {p['cost']: p['quota_share'] for p in top()}
        self.assertEqual({c: s['label'] for c, s in shares.items()}, {c: 'calibrated' for c in shares})
        big = shares[max(shares)]
        self.assertEqual(big['delta_percent'], round(max(shares) / 100 * 100, 2))
        self.assertEqual(big['calibration']['budget_usd'], 100.0)
        self.assertEqual(big['calibration']['spread'], None)
        text = self.run_cli('top')[1]
        self.assertRegex(text, r'≈\d+% of your weekly Claude limit \(your calibration, \d{4}-\d\d-\d\d\)')

    def add(self, call_id, when, out, turn, synthetic=False):
        with History(self.db) as h:
            r = why.AttributionRecord(harness='claude', provider='anthropic', timestamp=when, session_id='s1', call_id=call_id, model=MODEL, effort=None, project='app',
                                      entrypoint='cli', thread_kind='main', agent='main', fresh_input=0, cache_read=0, cache_write=0, output=out, reasoning=0, turn_id=turn,
                                      turn_confidence='derived', id_synthetic=synthetic,
                                      raw_usage={'input_tokens': 0, 'output_tokens': out, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0})
            h._insert(h.connection, _encode(normalize(r, 'm')))
            h.connection.commit()

    def top(self, *args):
        return {p['turn_id']: p for p in json.loads(self.run_cli('top', '--json', '--limit', '10', *args)[1])['prompts']}

    def test_a_filter_through_a_turn_still_calibrates_from_the_whole_turn(self):
        self.add('late', datetime(2026, 10, 2, 9, 30, tzinfo=UTC), 1_000_000, 't1')  # t1 now has an hour-apart second request
        self.run_cli('quota', 'set', '--harness', 'claude', '--window', '7d', '--budget-usd', '100')
        whole = self.top()['t1']
        cut = self.top('--start', '2026-10-02T09:15:00+00:00')['t1']  # the window keeps only the second request of the turn
        self.assertLess(cut['cost'], whole['cost'])
        self.assertEqual(cut['quota_share']['delta_percent'], whole['quota_share']['delta_percent'])
        self.assertEqual(whole['quota_share']['label'], 'calibrated')

    def test_ambiguous_requests_never_count_and_make_a_floor(self):
        self.add('amb', datetime(2026, 10, 1, 9, 5, tzinfo=UTC), 50_000_000, 't0', synthetic=True)
        self.run_cli('quota', 'set', '--harness', 'claude', '--window', '7d', '--budget-usd', '100')
        got = self.top()
        share = got['t0']['quota_share']
        self.assertTrue(share['lower_bound'])
        self.assertEqual(share['delta_percent'], round(10.0 / 100 * 100, 2))  # the identified 1M output tokens only
        self.assertIn('≥10% of your weekly Claude limit', self.run_cli('top')[1])
        self.assertFalse(got['t1']['quota_share']['lower_bound'])

    def test_help_describes_claude_and_codex_windows_separately(self):
        code, out, _ = self.run_cli('quota', 'calibrate', '--help')
        text = ' '.join(out.split())
        self.assertEqual(code, 0)
        for needle in ('Claude: anchors the window [resets - window, reading]', 'trailing 5h/7d and the reading is marked approximate', 'Codex: the window is always the trailing 5h/7d', 'only recorded'):
            self.assertIn(needle, text)
        readme = (Path(__file__).parent / 'README.md').read_text(encoding='utf-8')
        self.assertIn('**Codex:** always the trailing window', readme)

    def test_top_prices_reprices_a_reading_so_the_share_does_not_move_with_the_table(self):
        self.assertEqual(self.calibrate(used='50%')[0], 0)  # priced with the packaged table; the stored reading carries its identity
        self.assertEqual(budget.load(budget.path_for(self.db))['readings'][0]['table'], budget.table_id(TABLE))
        table = json.loads(json.dumps(TABLE))
        entry = next(m for m in table['models'] if m['model'] == MODEL)
        for k in ('input', 'cache_write_5m', 'cache_write_1h', 'cache_read', 'output'):
            if entry.get(k):
                entry[k] *= 2  # every price doubled
        prices = Path(self.tmp.name) / 'prices.json'
        prices.write_text(json.dumps(table))
        derive = budget.derive  # the stored reading is dated 2026-10-03: pin the clock so it does not age out of `keep` windows as real time passes
        with patch.object(budget, 'derive', lambda data, now=None, keep=budget.KEEP: derive(data, now or NOW, keep)):
            base = {p['turn_id']: p for p in json.loads(self.run_cli('top', '--json', '--limit', '5')[1])['prompts']}
            doubled = {p['turn_id']: p for p in json.loads(self.run_cli('top', '--json', '--limit', '5', '--prices', str(prices))[1])['prompts']}
        self.assertTrue(all(p['quota_share'] and p['quota_share']['label'] == 'calibrated' for p in base.values()))
        for turn, p in doubled.items():
            self.assertAlmostEqual(p['cost'], 2 * base[turn]['cost'])
            # the calibration is repriced with the same table, so cost / budget is unchanged: the share does not move
            self.assertAlmostEqual(p['quota_share']['exact_percent'], base[turn]['quota_share']['exact_percent'], places=9)
        # without a history to reprice from the reading is stale and gives no calibrated share
        self.assertEqual(budget.load_derived(budget.path_for(self.db), table=table), {})
        path = budget.path_for(self.db)
        data = budget.load(path)
        data['readings'][0]['table'] = 'old:000000000000'
        budget.save(path, data)
        self.assertIn('1 reading priced with another price table', self.run_cli('quota', 'show', '--keep', '1000')[1])

    def test_relative_price_changes_move_shares_after_repricing(self):
        # two models; the reading was priced with table A, the selected table B doubles one model: costs and the budget are recomputed, so the shares change
        cheap = rec('c', datetime(2026, 10, 2, 9, tzinfo=UTC), turn='cheap')
        dear = dict(rec('d', datetime(2026, 10, 2, 10, tzinfo=UTC), turn='dear'), model='claude-opus-5-5')
        records = [cheap, dear]
        read = budget.make_reading(records, TABLE, 'claude', '7d', '50%', '2026-10-08T09:00:00+00:00', '2026-10-03T12:00:00+00:00', NOW)
        table = json.loads(json.dumps(TABLE))
        for m in table['models']:
            if m['model'] == 'claude-opus-5-5':
                for k in ('input', 'cache_write_5m', 'cache_write_1h', 'cache_read', 'output'):
                    if m.get(k):
                        m[k] *= 2
        assigned = [('claude', 's1', r['turn_id'], 'own') for r in records]
        shares = lambda table, data: {k[2]: budget.share(budget.derive(data, NOW), 'claude', *v)['exact_percent'] for k, v in
                                       budget.turn_costs(records, assigned, lambda r: prompts._cost(r, table), table).items()}
        before = shares(TABLE, dict(readings=[read], budgets=[]))
        after = shares(table, budget.reprice(dict(readings=[read], budgets=[]), table, lambda: records))
        self.assertNotAlmostEqual(before['cheap'], after['cheap'], places=6)  # the unchanged model's share moves too: the budget grew with the other model's price
        self.assertNotAlmostEqual(before['dear'], after['dear'], places=6)
        self.assertAlmostEqual(after['cheap'] + after['dear'], before['cheap'] + before['dear'], places=6)  # the turns still add up to the reading's 50%

    def test_report_state_changes_with_a_budget(self):
        html = Path(self.tmp.name) / 'r.html'
        self.assertEqual(self.run_cli('report', '--html', str(html), '--if-changed')[0], 0)
        self.assertIn('"skipped": true', self.run_cli('report', '--html', str(html), '--if-changed')[1])
        self.run_cli('quota', 'set', '--harness', 'claude', '--window', '7d', '--budget-usd', '100')
        self.assertNotIn('"skipped": true', self.run_cli('report', '--html', str(html), '--if-changed')[1])


class Report(unittest.TestCase):
    def build(self, **kw):
        recs = [rec('a', datetime(2026, 10, 1, 9, tzinfo=UTC)), rec('b', datetime(2026, 10, 2, 9, tzinfo=UTC), out=2_000_000)]
        derived = [dict(harness='claude', minutes=10080, source='readings', budget_usd=900.0, readings=3, spread=[700.0, 1100.0], date='2026-10-03')]
        return report.build_report(recs, {}, now=NOW, budgets=kw.pop('budgets', derived), **kw)

    def test_payload_has_calibrated_shares_and_the_note(self):
        payload = self.build(redact=False)
        shares = payload['quota_shares']
        self.assertEqual({v['label'] for v in shares.values()}, {'calibrated'})
        self.assertEqual(sorted(round(v['percent'], 2) for v in shares.values()), [round(c / 9, 2) for c in sorted((cost_of([rec('a', NOW)]), cost_of([rec('b', NOW, 2_000_000)])))])
        self.assertEqual(next(iter(shares.values()))['date'], '2026-10-03')
        self.assertEqual(payload['quota_calibration'], [dict(harness='claude', minutes=10080, plan=None, source='readings', budget_usd=900.0, readings=3, spread=[700.0, 1100.0], date='2026-10-03')])

    def test_shared_report_has_no_calibrated_share_or_budget(self):
        payload = self.build(redact=True)
        self.assertNotIn('quota_calibration', payload)
        self.assertNotIn('quota_shares', payload)  # with the turn costs a percentage would give the budget away
        blob = json.dumps(payload)
        for needle in ('calibrated', 'calibration', '"lower_bound": true'):
            self.assertNotIn(needle, blob)
        self.assertNotIn('"budget_usd"', blob)

    def test_the_card_percent_is_full_precision_for_the_page_to_floor(self):
        t = datetime(2026, 10, 1, 9, tzinfo=UTC)
        turn = [rec('p', t, turn='t'), dict(rec('q', t, turn='t'), id_synthetic=True)]  # $10 identified + an ambiguous request: a floor
        derived = [dict(harness='claude', minutes=10080, source='manual', budget_usd=1004.0, readings=0, spread=None, date='2026-10-03')]
        card = next(iter(report.build_report(turn, {}, redact=False, now=NOW, budgets=derived)['quota_shares'].values()))
        self.assertAlmostEqual(card['percent'], 10 / 1004 * 100, places=12)  # 0.996...: the page floors it to 0 and shows 'unknown', not '≥ 1 %'
        self.assertTrue(card['lower_bound'])

    def test_the_card_uses_the_whole_turn_and_flags_a_floor(self):
        t = datetime(2026, 10, 1, 9, tzinfo=UTC)
        whole = [rec('p', t, turn='t'), dict(rec('q', t + timedelta(minutes=1), out=9_000_000, turn='t'), id_synthetic=True), rec('u', t + timedelta(minutes=2), turn='t')]
        whole[2]['model'] = 'no-such-model'
        derived = [dict(harness='claude', minutes=10080, source='manual', budget_usd=100.0, readings=0, spread=None, date='2026-10-03')]
        # a report filtered to the first request only still prices the card from the whole turn (universe)
        payload = report.build_report(whole[:1], {}, redact=False, universe=whole, now=NOW, budgets=derived)
        card = next(iter(payload['quota_shares'].values()))
        self.assertEqual((card['label'], card['lower_bound'], card['percent']), ('calibrated', True, round(cost_of(whole[:1]) / 100 * 100, 12)))

    def test_nothing_changes_without_a_calibration(self):
        plain = self.build(budgets=None)
        self.assertNotIn('quota_shares', plain)
        self.assertNotIn('quota_calibration', plain)
        self.assertEqual(self.build(budgets=[]), plain)

    def test_strings_and_markup_in_both_languages(self):
        page = report.render_report(self.build(redact=False))
        i18n = json.loads(gzip.decompress(base64.b64decode(re.search(r'id="report-i18n"[^>]*>([^<]+)<', page).group(1))).decode())
        self.assertEqual(i18n['sv']['qs_cal'], '≈ {n} % av {w} (din kalibrering)')
        self.assertEqual(i18n['en']['qs_cal'], '≈ {n}% of {w} (your calibration)')
        for lang in ('sv', 'en'):
            for key in ('qs_lt1_cal', 'qs_cal_title', 'qc_title', 'qc_p', 'qc_manual', 'qc_readings'):
                self.assertTrue(i18n[lang][key], (lang, key))
        self.assertIn('id="quota-calibration" class="hidden"', page)
        for lang in ('sv', 'en'):
            self.assertTrue(i18n[lang]['qs_cal_lb'] and i18n[lang]['qs_cal_unknown'], lang)
            self.assertNotIn('inflat', i18n[lang]['qc_p'])
        self.assertIn('för liten', i18n['sv']['qc_p'])
        self.assertIn('too small', i18n['en']['qc_p'])
        self.assertIn("s.lower_bound", page.split('<script', 1)[0] + page)


RESETS = datetime(2026, 10, 8, 9, tzinfo=UTC)


def hit(at, cost_window=(None, None), reached='five_hour', minutes=300, harness='claude', plan=None, resets=None, limit_id=None):
    """A limit hit as limits.limit_hits shapes it (only the fields budget reads)."""
    resets = resets or at + timedelta(hours=1)
    start = resets - timedelta(minutes=minutes) if harness == 'claude' else at - timedelta(minutes=minutes)
    return dict(harness=harness, at=at.isoformat(), reached=reached, window_minutes=minutes, resets_at=resets.isoformat(), rolling=harness != 'claude',
                window=dict(start=start.isoformat(), end=at.isoformat()), origin=dict(plan_type=plan, limit_id=limit_id))


def snap(t, used, minutes=10080, due=RESETS):
    return dict(harness='claude', account='claude', t=t, used_percent=used, window=(minutes, due.isoformat()), key=('claude', 'claude', minutes, due.isoformat(), None, 0, 0))


class Automatic(unittest.TestCase):
    """Issue #116: budgets from limit hits and statusline readings already in the history; never stored."""
    T = datetime(2026, 10, 3, 9, tzinfo=UTC)

    def test_a_budget_from_one_limit_hit(self):
        recs = [rec('a', self.T - timedelta(hours=2)), rec('b', self.T - timedelta(hours=1), out=2_000_000)]
        auto, skipped = budget.auto_budgets(recs, [hit(self.T)], [], TABLE)
        got = auto[('claude', 300, None)]
        self.assertAlmostEqual(got['budget_usd'], cost_of(recs))  # 100% of the window is what the logs saw in it
        self.assertEqual((got['source'], got['points'], got['spread'], skipped), ('limit_hit', 1, [got['budget_usd']] * 2, {}))
        self.assertEqual((got['first_date'], got['date']), ('2026-10-03', '2026-10-03'))

    def test_a_budget_from_several_limit_hits_is_the_median_of_the_last_windows(self):
        recs, hits = [], []
        for i, out in enumerate((1_000_000, 3_000_000, 2_000_000)):
            t = self.T + timedelta(days=i)
            recs.append(rec(f'r{i}', t - timedelta(hours=1), out=out))
            hits.append(hit(t))
        auto, _ = budget.auto_budgets(recs, hits, [], TABLE)
        costs = sorted(cost_of([r]) for r in recs)
        got = auto[('claude', 300, None)]
        self.assertAlmostEqual(got['budget_usd'], costs[1])
        self.assertEqual((got['points'], got['windows']), (3, 3))
        self.assertEqual([round(v, 6) for v in got['spread']], [round(costs[0], 6), round(costs[2], 6)])
        self.assertEqual(budget.auto_budgets(recs, hits, [], TABLE, keep=1)[0][('claude', 300, None)]['points'], 1)  # only the latest window

    def test_a_budget_from_statusline_rises(self):
        recs = [rec('a', self.T + timedelta(minutes=30), out=2_000_000)]
        snaps = [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 30)]
        auto, _ = budget.auto_budgets(recs, [], snaps, TABLE)
        got = auto[('claude', 10080, None)]
        self.assertAlmostEqual(got['budget_usd'], cost_of(recs) / 0.2)
        self.assertEqual((got['source'], got['points']), ('statusline', 1))

    def test_small_movements_are_ignored_and_accumulate_to_the_threshold(self):
        recs = [rec('a', self.T + timedelta(minutes=30), out=2_000_000), rec('b', self.T + timedelta(minutes=90), out=2_000_000)]
        small = [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 14), snap(self.T + timedelta(minutes=100), 9)]
        self.assertEqual(budget.auto_budgets(recs, [], small, TABLE), ({}, {}))
        # 10 -> 14 is ignored, but the anchor stays at 10, so 10 -> 16 is one point of 6 points over the cost since the anchor
        more = [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 14), snap(self.T + timedelta(minutes=100), 16)]
        got = budget.auto_budgets(recs, [], more, TABLE)[0][('claude', 10080, None)]
        self.assertAlmostEqual(got['budget_usd'], cost_of(recs) / 0.06)
        self.assertEqual(got['points'], 1)

    def test_a_window_with_little_cost_is_skipped_and_counted(self):
        tiny = [rec('a', self.T + timedelta(minutes=30), out=1_000)]
        auto, skipped = budget.auto_budgets(tiny, [hit(self.T + timedelta(hours=1))], [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 40)], TABLE)
        self.assertEqual((auto, skipped), ({}, {'little_cost': 2}))

    def test_unpriced_and_ambiguous_requests(self):
        t = self.T + timedelta(minutes=30)
        unpriced = [rec('a', t, out=2_000_000), dict(rec('b', t), model='no-such-model')]
        snaps = [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 40)]
        self.assertEqual(budget.auto_budgets(unpriced, [hit(self.T + timedelta(hours=1))], snaps, TABLE), ({}, {'unpriced': 2}))
        ambiguous = [rec('a', t, out=2_000_000), dict(rec('b', t, out=50_000_000), id_synthetic=True)]  # an ambiguous request is in no cost
        got = budget.auto_budgets(ambiguous, [], snaps, TABLE)[0][('claude', 10080, None)]
        self.assertAlmostEqual(got['budget_usd'], cost_of(ambiguous[:1]) / 0.3)

    def test_only_the_subscription_provider_counts(self):
        t = self.T + timedelta(minutes=30)
        other = [dict(rec('a', t, out=2_000_000), provider='openrouter')]
        self.assertEqual(budget.auto_budgets(other, [hit(self.T + timedelta(hours=1))], [snap(self.T, 10), snap(self.T + timedelta(minutes=60), 40)], TABLE), ({}, {'little_cost': 2}))

    def test_codex_window_full_hits_are_a_per_plan_fallback(self):
        recs = [rec('a', self.T - timedelta(hours=1), harness='codex', plan='pro', out=2_000_000), rec('b', self.T - timedelta(hours=1), harness='codex', plan='team', out=9_000_000)]
        auto, skipped = budget.auto_budgets(recs, [hit(self.T, reached='window_full', harness='codex', plan='pro')], [], TABLE)
        self.assertEqual(list(auto), [('codex', 300, 'pro')])
        self.assertAlmostEqual(auto[('codex', 300, 'pro')]['budget_usd'], cost_of(recs[:1]))
        self.assertEqual(budget.auto_budgets(recs, [hit(self.T, reached='window_full', harness='codex')], [], TABLE), ({}, {'no_plan': 1}))

    def test_two_accounts_counters_in_one_window_are_not_one_80_point_rise(self):
        # two sessions report different counters (10% and 90%) of one window instance; the real snapshot processing splits them into two counters
        base = datetime(2026, 10, 3, 9, tzinfo=UTC)
        recs = [rec(f'x{i}', base + timedelta(minutes=i), out=2_000_000, session='sa' if i % 2 else 'sb') for i in range(8)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'claude-quota.jsonl'
            rows = [dict(ts=(base + timedelta(minutes=i, seconds=30)).isoformat(), session='sa' if i % 2 else 'sb', seven_day=dict(used_percent=10 if i % 2 else 90, resets_at=RESETS.isoformat()))
                    for i in range(8)]
            path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            snaps = quota_share.snapshots_from_records(recs, claude=path)
        self.assertEqual(len({s['key'][5] for s in snaps}), 2)
        self.assertEqual(budget.auto_budgets(recs, [], snaps, TABLE), ({}, {'ambiguous': 1}))
        # a limit hit in the same split window is not one inflated budget either (and a hit in another window still counts)
        window_hit = hit(base + timedelta(minutes=8), minutes=10080, reached='seven_day', resets=RESETS)
        self.assertEqual(budget.auto_budgets(recs, [window_hit], snaps, TABLE), ({}, {'ambiguous': 2}))
        later = hit(base + timedelta(days=10), minutes=10080, reached='seven_day', resets=RESETS + timedelta(days=7))
        got, skipped = budget.auto_budgets(recs + [rec('late', base + timedelta(days=9), out=2_000_000)], [later], snaps, TABLE)
        self.assertEqual((list(got), skipped), ([('claude', 10080, None)], {'ambiguous': 1}))

    def test_a_custom_codex_limit_never_feeds_or_receives_the_default_budget(self):
        custom = lambda r: dict(r, quota=dict(r['quota'], limit_id='codex_bengalfox'))
        t = self.T - timedelta(hours=1)
        recs = [rec('d', t, harness='codex', out=2_000_000), custom(rec('c', t, harness='codex', out=9_000_000))]
        hits = [hit(self.T, reached='window_full', harness='codex', plan='pro', limit_id='codex'), hit(self.T, reached='window_full', harness='codex', plan='pro', limit_id='codex_bengalfox')]
        auto, skipped = budget.auto_budgets(recs, hits, [], TABLE)
        self.assertEqual(skipped, {'other_limit': 1})
        self.assertAlmostEqual(auto[('codex', 300, 'pro')]['budget_usd'], cost_of(recs[:1]))  # the custom limit's request is not in the default window
        assigned = prompts.assign_prompts(recs)
        costs = budget.turn_costs(recs, assigned, lambda r: prompts._cost(r, TABLE), TABLE)
        self.assertEqual(costs[('codex', 's1', 'd')][2], 'pro')
        self.assertEqual(costs[('codex', 's1', 'c')][2], budget.MIXED)  # no default-limit budget fits a turn on another limit
        self.assertIsNone(budget.share(auto, 'codex', *costs[('codex', 's1', 'c')]))


    def test_a_plan_less_custom_limit_request_makes_the_turn_mixed(self):
        t = self.T
        custom = dict(rec('c', t + timedelta(minutes=1), harness='codex', turn='t', out=9_000_000), quota={'limit_id': 'codex_bengalfox', 'plan_type': None, 'reached': None, 'windows': []})
        recs = [rec('d', t, harness='codex', plan='pro', turn='t', out=2_000_000), custom]
        costs = budget.turn_costs(recs, prompts.assign_prompts(recs), lambda r: prompts._cost(r, TABLE), TABLE)
        self.assertEqual(costs[('codex', 's1', 't')][2], budget.MIXED)

    def test_manual_budgets_and_readings_win(self):
        auto = {('claude', 10080, None): dict(budget_usd=50.0, source='limit_hit', readings=1, points=1, windows=1, spread=[50.0, 50.0], first_date='2026-10-03', date='2026-10-03'),
                ('claude', 300, None): dict(budget_usd=9.0, source='statusline', readings=1, points=1, windows=1, spread=[9.0, 9.0], first_date='2026-10-03', date='2026-10-03')}
        manual = {('claude', 10080, None): dict(budget_usd=100.0, source='manual', readings=0, spread=None, date='2026-10-01')}
        merged = budget.combine(manual, auto)
        self.assertEqual(merged, manual)  # not even the automatic 5-hour one is mixed in
        self.assertEqual(budget.share(merged, 'claude', 4.0)['label'], 'calibrated')
        self.assertEqual(budget.combine({}, auto), auto)
        self.assertEqual(budget.share(auto, 'claude', 5.0)['label'], 'auto-calibrated')

    def test_an_auto_share_only_without_an_observed_or_estimated_share(self):
        auto = {('claude', 10080, None): dict(budget_usd=100.0, source='limit_hit', readings=5, points=5, windows=3, spread=[80.0, 130.0], by_source={'limit_hit': 5}, first_date='2026-09-20', date='2026-10-03', used=True, not_used=None)}
        observed = dict(window_minutes=10080, delta_percent=3, label='observed', before=1, after=4, shared_with=0)
        items = [dict(harness='claude', session='s', turn_id=t, quota_share=q) for t, q in (('a', None), ('b', observed), ('c', dict(observed, label='estimate')))]
        costs = {('claude', 's', t): (4.0, False, None) for t in 'abc'}
        budget.mark_turns(items, auto, costs)
        self.assertEqual([i['quota_share']['label'] for i in items], ['auto-calibrated', 'observed', 'estimate'])
        self.assertEqual(quota_share.line(items[0]['quota_share'], 'claude'), '≈4% of the weekly Claude limit (estimated from 5 limit hits)')
        sl = dict(auto[('claude', 10080, None)], source='statusline', by_source={'statusline': 12})
        self.assertEqual(quota_share.line(budget.share({('claude', 300, None): sl}, 'claude', 20.0), 'claude'), '≈20% of the 5-hour Claude limit (estimated from 12 statusline readings)')
        both = dict(sl, by_source={'limit_hit': 1, 'statusline': 12})
        self.assertEqual(quota_share.line(budget.share({('claude', 300, None): both}, 'claude', 20.0), 'claude'), '≈20% of the 5-hour Claude limit (estimated from 1 limit hit and 12 statusline readings)')
        lb = budget.share(auto, 'claude', 4.0, lower_bound=True)
        self.assertEqual(quota_share.line(lb, 'claude'), '≥4% of the weekly Claude limit (estimated from 5 limit hits)')

    def pts(self, *usd, days=None, source='limit_hit'):
        days = days or range(len(usd))
        return [dict(harness='claude', minutes=10080, plan=None, source=source, usd=u, cost=u, percent=100.0, at=self.T + timedelta(days=d), window_end=self.T + timedelta(days=d, hours=1)) for u, d in zip(usd, days)]

    def test_too_little_or_inconsistent_evidence_is_listed_but_not_used(self):
        key = ('claude', 10080, None)
        for usd, days, reason in (((90.0,), None, 'not enough evidence yet (1 of 3 points)'), ((90.0, 100.0), None, 'not enough evidence yet (2 of 3 points)'),
                                  ((90.0, 100.0, 95.0), (0, 0, 0), 'not enough evidence yet (3 points in 1 of 2 windows)'),
                                  ((10.0, 50.0, 20.0), None, 'points disagree too much (spread ×5.0)')):
            auto = budget.derive_auto(self.pts(*usd, days=days))
            self.assertEqual((auto[key]['used'], auto[key]['not_used']), (False, reason))
            self.assertEqual(budget.combine({}, auto), {})  # no share
            self.assertIsNone(budget.share(budget.combine({}, auto), 'claude', 4.0))
        ok = budget.derive_auto(self.pts(90.0, 100.0, 95.0, days=(0, 1, 1)))[key]
        self.assertEqual((ok['used'], ok['not_used'], ok['windows']), (True, None, 2))
        self.assertEqual(budget.share(budget.combine({}, {key: ok}), 'claude', 9.5)['label'], 'auto-calibrated')
        four = budget.derive_auto(self.pts(10.0, 40.0, 20.0))[key]  # exactly 4x is still consistent
        self.assertTrue(four['used'])

    def test_points_whose_window_overlaps_the_holiday_2x_campaign_are_flagged_but_kept(self):  # TOKEN-305
        key = ('claude', 10080, None)
        start, end = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc), datetime(2027, 1, 4, 0, 0, tzinfo=timezone.utc)
        week = timedelta(days=7)

        def point(usd, window_end, harness='claude', plan=None):
            return dict(harness=harness, minutes=10080, plan=plan, source='limit_hit', usd=usd, cost=usd, percent=100.0, at=window_end - timedelta(hours=1), window_end=window_end)
        pts = [point(95.0, datetime(2026, 12, 14, 12, tzinfo=timezone.utc)),      # entirely before
               point(100.0, datetime(2026, 12, 25, 12, tzinfo=timezone.utc)),     # inside
               point(105.0, datetime(2027, 1, 8, 12, tzinfo=timezone.utc)),       # starts inside, ends after: overlaps
               point(98.0, datetime(2027, 1, 12, 12, tzinfo=timezone.utc))]       # entirely after
        e = budget.derive_auto(pts)[key]
        self.assertEqual((e['campaign_points'], e['points'], e['used'], e['budget_usd']), (2, 4, True, 99.0))  # kept in the median
        # boundaries are [start, end): a window ending exactly at the start, or beginning exactly at the end, does not overlap
        edge = budget.derive_auto([point(90.0, start), point(100.0, end + week), point(95.0, start + timedelta(seconds=1)), point(98.0, end + week - timedelta(seconds=1))])[key]
        self.assertEqual(edge['campaign_points'], 2)
        single = budget.derive_auto([point(100.0, start + timedelta(days=2)), point(95.0, datetime(2026, 12, 14, 12, tzinfo=timezone.utc)), point(99.0, datetime(2026, 12, 7, 12, tzinfo=timezone.utc))])[key]
        text = budget.render({'readings': [], 'budgets': []}, {}, start + timedelta(days=5), 8, {key: single})
        self.assertIn('1 point measured in a window that overlaps the holiday "2x" limits (reported by third-party sources', text)
        self.assertIn('US Pacific time', text)
        self.assertIn('not confirmed which limits changed', text)
        plain = budget.derive_auto(self.pts(90.0, 100.0, 95.0, days=(0, 1, 1)))[key]
        self.assertNotIn('campaign_points', plain)
        self.assertNotIn('holiday', budget.render({'readings': [], 'budgets': []}, {}, self.T + timedelta(days=5), 8, {key: plain}))
        codex = [dict(p, harness='codex', plan='team') for p in pts]
        self.assertNotIn('campaign_points', budget.derive_auto(codex)[('codex', 10080, 'team')])  # Anthropic's promotion does not apply to other vendors

    def test_low_limit_hit_outliers_are_excluded_when_upper_cluster_agrees(self):
        key = ('claude', 300, None)
        base = [
            dict(harness='claude', minutes=300, plan=None, source='limit_hit', usd=u, cost=u, percent=100.0,
                 at=self.T + timedelta(days=d), window_end=self.T + timedelta(days=d, hours=5))
            for u, d in ((6.73, 0), (99.0, 1), (105.0, 2), (110.44, 3))
        ]
        auto = budget.derive_auto(base)
        entry = auto[key]
        self.assertTrue(entry['used'])
        self.assertIsNone(entry['not_used'])
        self.assertEqual(entry['points'], 3)
        self.assertEqual(entry['windows'], 3)
        self.assertAlmostEqual(entry['budget_usd'], 105.0, places=2)
        self.assertEqual(entry['spread'], [99.0, 110.44])
        self.assertEqual(entry['excluded_low_limit_hits'], {'count': 1, 'min_usd': 6.73})
        rendered = budget.render({'readings': [], 'budgets': []}, {}, self.T + timedelta(days=4), 8, auto)
        self.assertIn('1 low limit hit from $6.73 excluded as partial coverage', rendered)

        # Low-side statusline point is NOT dropped as a limit_hit outlier
        mixed = [
            dict(harness='claude', minutes=300, plan=None, source='statusline', usd=6.73, cost=1.0, percent=15.0,
                 at=self.T + timedelta(days=0), window_end=self.T + timedelta(days=0, hours=5)),
            *base[1:],
        ]
        m_entry = budget.derive_auto(mixed)[key]
        self.assertFalse(m_entry['used'])
        self.assertNotIn('excluded_low_limit_hits', m_entry)
        self.assertIn('points disagree too much', m_entry['not_used'])

        # Dropping low limit_hit leaving fewer than AUTO_MIN_POINTS stays not_used
        too_few = [base[0], base[1], base[2]]
        f_entry = budget.derive_auto(too_few)[key]
        self.assertFalse(f_entry['used'])
        self.assertNotIn('excluded_low_limit_hits', f_entry)

        # Interspersed low limit_hit outlier (older than latest kept point) is dropped
        interspersed = [
            dict(harness='claude', minutes=300, plan=None, source='limit_hit', usd=u, cost=u, percent=100.0,
                 at=self.T + timedelta(days=d), window_end=self.T + timedelta(days=d, hours=5))
            for u, d in ((99.0, 0), (6.73, 1), (105.0, 2), (110.44, 3))
        ]
        i_entry = budget.derive_auto(interspersed)[key]
        self.assertTrue(i_entry['used'])
        self.assertEqual(i_entry['excluded_low_limit_hits'], {'count': 1, 'min_usd': 6.73})

        # Newer low limit_hit cluster (real quota cut / downgrade) is NOT dropped
        downgrade = [
            dict(harness='claude', minutes=300, plan=None, source='limit_hit', usd=u, cost=u, percent=100.0,
                 at=self.T + timedelta(days=d), window_end=self.T + timedelta(days=d, hours=5))
            for u, d in ((99.0, 0), (105.0, 1), (110.44, 2), (18.0, 3), (20.0, 4))
        ]
        d_entry = budget.derive_auto(downgrade)[key]
        self.assertFalse(d_entry['used'])
        self.assertNotIn('excluded_low_limit_hits', d_entry)
        self.assertIn('points disagree too much', d_entry['not_used'])

    def test_an_automatic_budget_says_how_many_windows_old_its_newest_point_is(self):
        key = ('claude', 10080, None)
        pts = self.pts(90.0, 100.0, 95.0, days=(0, 1, 1))
        end = max(p['window_end'] for p in pts)
        self.assertNotIn('stale', budget.derive_auto(pts)[key])  # without `now` nothing changes
        fresh = budget.derive_auto(pts, now=end + timedelta(days=3))[key]
        self.assertEqual((fresh['stale'], fresh['age_windows'], fresh['used']), (False, 0, True))
        old = budget.derive_auto(pts, now=end + timedelta(days=15))[key]
        self.assertEqual((old['stale'], old['age_windows'], old['used']), (True, 2, True))  # informational: the budget is still used
        self.assertIn('STALE: no newer point for 2 windows', budget.render({'readings': [], 'budgets': []}, {}, end, 8, {key: old}))

    def test_gap_is_reading_times_budget_minus_logged_cost_as_a_range(self):
        key = ('claude', 10080, None)
        auto = {key: dict(budget_usd=596.0, spread=[359.0, 815.0], used=True, source='statusline')}
        reading = dict(harness='claude', minutes=10080, used=0.43, cost_usd=143.0, unpriced_requests=0, approximate=False, plan=None)
        g = budget.gap(reading, {}, auto)
        self.assertEqual((g['budget_source'], round(g['logged_percent']), round(g['unexplained_usd'])), ('automatic', 24, 113))
        self.assertEqual([round(x) for x in g['unexplained_usd_range']], [11, 207])
        self.assertAlmostEqual(g['implied_budget_usd'], 332.558, places=2)
        self.assertIn('not explained by the priced, attributable requests', budget.render_gap(g))
        self.assertEqual(budget.gap(reading, {('claude', 10080, None): dict(budget_usd=500.0, spread=None, source='manual')}, {})['budget_usd'], 500.0)
        plan = budget.gap(dict(reading, plan='pro'), {('claude', 10080, None): dict(budget_usd=500.0, spread=None, source='manual')}, {})  # plan-less budget serves a plan, as shares do
        self.assertEqual(plan['budget_usd'], 500.0)
        self.assertIn('inflate every share', budget.render_gap(g))
        zero = budget.gap(dict(reading, used=0.0), {}, auto)  # right after a reset: nothing expected, the logged cost is still shown
        self.assertEqual((zero['unexplained_usd'] < 0, zero['implied_budget_usd']), (True, None))
        manual5 = {('claude', 300, None): dict(budget_usd=50.0, spread=None, source='manual')}
        self.assertIsNone(budget.gap(reading, manual5, auto)['budget_usd'])  # a manual 5-hour budget hides the automatic weekly one, as for shares
        self.assertEqual(budget.parse_used('0%', True), 0.0)
        self.assertRaises(ValueError, budget.parse_used, '0%')
        more = budget.gap(dict(reading, used=0.10), {}, auto)  # logged more than the budget predicts: negative, not clamped
        self.assertLess(more['unexplained_usd'], 0)
        text = budget.render_gap(more)
        self.assertIn('more was logged than the budget predicts', text)
        self.assertIn('mid-week meter reset', text)
        self.assertNotIn('Likely places', text)
        self.assertNotIn('Rerun with --resets', text)  # an exact window needs no warning
        anchored = dict(reading, used=0.22, resets_at='2026-12-31T19:00:00+00:00', taken_at='2026-12-26T15:27:00+00:00')  # TOKEN-305: hint to record the reading
        hint = budget.render_gap(budget.gap(anchored, {}, auto))
        self.assertIn('tokenatlas quota snapshot --7d 22 --resets-7d 2026-12-31T19:00:00+00:00 --at 2026-12-26T15:27:00+00:00', hint)
        self.assertNotIn('quota snapshot', budget.render_gap(budget.gap(reading, {}, auto)))  # no anchored reset: no exact command
        five = budget.render_gap(budget.gap(dict(anchored, minutes=300, used=0.075, resets_at='2026-12-26T18:00:00+00:00'), {}, {('claude', 300, None): dict(auto[key])}))
        self.assertIn('quota snapshot --5h 7.5 --resets-5h 2026-12-26T18:00:00+00:00', five)
        self.assertNotIn('quota snapshot', budget.render_gap(budget.gap(dict(anchored, used=0.0), {}, auto)))  # a 0% reading has no implied budget
        self.assertNotIn('quota snapshot', budget.render_gap(budget.gap(dict(anchored, bucket='gemini'), {}, auto)))
        self.assertNotIn('quota snapshot', budget.render_gap(budget.gap(dict(anchored, harness='codex'), {}, auto)))
        approx = budget.render_gap(budget.gap(dict(reading, used=0.10, approximate=True), {}, auto))  # TOKEN-304: a trailing window that counts usage from before the reset logs more than the budget predicts
        self.assertIn('approximate window: no --resets', approx)
        self.assertIn('Rerun with --resets', approx)
        self.assertNotIn('Rerun with --resets', budget.render_gap(budget.gap(dict(reading, approximate=True), {}, auto)))  # a positive gap is not alarming
        manual = {key: dict(budget_usd=332.0, spread=None, source='manual')}
        self.assertEqual(budget.gap(reading, manual, auto)['budget_source'], 'manual')
        none = budget.gap(reading, {}, {key: dict(auto[key], used=False)})
        self.assertIsNone(none['budget_usd'])
        self.assertIn('no budget to compare', budget.render_gap(none))

    def test_a_share_above_a_whole_window_is_unknown_not_a_number(self):
        auto = {('claude', 10080, None): dict(budget_usd=2.0, source='limit_hit', readings=3, points=3, windows=2, spread=[1.0, 3.0], by_source={'limit_hit': 3}, first_date='2026-09-20', date='2026-10-03', used=True)}
        got = budget.share(auto, 'claude', 5.0)
        self.assertEqual((got['label'], got['delta_percent'], got['unfit']), ('auto-calibrated', None, True))
        self.assertEqual(quota_share.line(got, 'claude'), 'share unknown: the automatic estimate does not fit this turn')
        recs = [rec('big', self.T, out=2_000_000), rec('small', self.T + timedelta(hours=1), out=1_000)]
        auto[('claude', 10080, None)]['budget_usd'] = cost_of(recs[:1]) / 2  # the big turn is 200% of the window
        self.assertEqual(budget.over_cap(auto, {}, recs, TABLE), 1)
        self.assertEqual(budget.share(auto, 'claude', cost_of(recs[1:]))['label'], 'auto-calibrated')
        self.assertIn('1 turn over 100% of a window with the automatic budget', budget.render(budget._empty(), {}, NOW, 8, auto, {}, 1))
        self.assertEqual(budget.over_cap(auto, {}, recs[1:], TABLE), 0)
        self.assertEqual(budget.over_cap(auto, {}, recs, TABLE, measured={('claude', 's1', 'big')}), 0)  # it has an observed or estimated share: that wins
        manual = {('claude', 10080, None): dict(budget_usd=10_000.0, source='manual', readings=0, spread=None, date='2026-10-01')}
        self.assertEqual(budget.over_cap(auto, manual, recs, TABLE), 0)  # top shows the manual share
        self.assertEqual([budget.auto_status(manual, ('claude', 10080, None), auto[('claude', 10080, None)]), budget.auto_status({}, ('claude', 10080, None), auto[('claude', 10080, None)]),
                          budget.auto_status({}, ('claude', 10080, None), dict(auto[('claude', 10080, None)], used=False, not_used='x'))], ['overridden', 'used', 'not_used'])
        manual = {('claude', 10080, None): dict(budget_usd=2.0, source='manual', readings=0, spread=None, date='2026-10-01')}
        self.assertEqual(budget.share(manual, 'claude', 5.0)['delta_percent'], 250.0)  # manual calibration is unchanged

    def report(self, redact):
        t = self.T
        recs = [rec(f'r{i}', t + timedelta(days=i) - timedelta(hours=1), out=1_000_000) for i in range(3)] + [rec('c', t + timedelta(days=10), out=500_000)]
        hits = [hit(t + timedelta(days=i)) for i in range(3)]
        return report.build_report(recs, {}, now=NOW, redact=redact, all_hits=hits)

    def test_private_report_has_auto_shares_and_shared_report_has_none(self):
        private = self.report(False)
        self.assertEqual({v['label'] for v in private['quota_shares'].values()}, {'auto-calibrated'})
        self.assertEqual({(v['source'], v['hits'], v['readings']) for v in private['quota_shares'].values()}, {('limit_hit', 3, 0)})
        self.assertEqual((private['quota_calibration'][0]['source'], private['quota_calibration'][0]['readings']), ('limit_hit', 3))
        shared = json.dumps(self.report(True))
        for needle in ('auto-calibrated', 'quota_calibration', 'quota_shares', 'budget_usd', 'limit_hit"'):
            self.assertNotIn(needle, shared)

    def test_a_share_that_does_not_fit_is_unknown_in_the_report_payload(self):
        t = self.T
        recs = [rec(f'r{i}', t + timedelta(days=i) - timedelta(hours=1), out=1_000_000) for i in range(3)] + [rec('big', t + timedelta(days=10), out=9_000_000)]  # 9x a window's cost
        payload = report.build_report(recs, {}, now=NOW, redact=False, all_hits=[hit(t + timedelta(days=i)) for i in range(3)])
        shares = payload['quota_shares']
        unfit = [v for v in shares.values() if v['unfit']]
        self.assertEqual(len(unfit), 1)
        self.assertEqual((unfit[0]['label'], unfit[0]['percent'], unfit[0]['hits'], unfit[0]['readings']), ('auto-calibrated', None, 3, 0))
        self.assertTrue(all(v['percent'] is not None and v['percent'] <= 100 for v in shares.values() if not v['unfit']))

    def test_strings_in_both_languages(self):
        page = report.render_report(self.report(False))
        i18n = json.loads(gzip.decompress(base64.b64decode(re.search(r'id="report-i18n"[^>]*>([^<]+)<', page).group(1))).decode())
        for lang in ('sv', 'en'):
            for key in ('qs_auto', 'qs_auto_lt1', 'qs_auto_lb', 'qs_auto_unknown', 'qs_auto_title', 'qc_auto', 'qs_src_limit_hit', 'qs_src_statusline', 'qs_src_limit_hit_statusline', 'qs_ev_hit1', 'qs_ev_hits', 'qs_ev_read1', 'qs_ev_reads', 'qs_ev_and', 'qs_auto_unfit'):
                self.assertTrue(i18n[lang][key], (lang, key))
        self.assertEqual(i18n['en']['qs_auto'], '≈ {n}% of {w} (estimated from {src})')


class AttributionRevision(unittest.TestCase):
    def setUp(self):
        self.start = NOW - timedelta(days=1)
        self.direct = rec('direct', self.start, harness='codex', plan='pro', turn='direct')
        self.inherited = dict(rec('inherited', self.start + timedelta(hours=1), harness='codex', plan=None, turn='inherited'),
                              quota={'limit_id': 'codex', 'plan_type': None, 'reached': None, 'windows': []}, plan='pro')
        self.data = dict(readings=[dict(reading(0.5, 999.0, NOW, harness='codex'), plan='pro', table=budget.table_id(TABLE), excluded_requests=1)], budgets=[])

    def test_same_table_legacy_codex_reading_reprices_inherited_plan_requests(self):
        for old_revision in (None, 0):
            with self.subTest(old_revision=old_revision):
                legacy = dict(self.data['readings'][0])
                if old_revision is not None:
                    legacy['attribution_revision'] = old_revision
                got = budget.reprice({'readings': [legacy], 'budgets': []}, TABLE, lambda: [self.direct, self.inherited])
                self.assertEqual(len(got['readings']), 1)
                updated = got['readings'][0]
                self.assertEqual(updated['cost_usd'], cost_of([self.direct, self.inherited]))
                self.assertEqual(updated['excluded_requests'], 0)
                self.assertEqual(updated['attribution_revision'], budget.ATTRIBUTION_REVISION)

    def test_current_revision_does_not_read_history(self):
        current = dict(self.data['readings'][0], attribution_revision=budget.ATTRIBUTION_REVISION)
        data = {'readings': [current], 'budgets': []}
        got = budget.reprice(data, TABLE, lambda: self.fail('current calibration should not read history'))
        self.assertEqual(got, data)

    def test_stale_codex_reading_without_history_is_dropped(self):
        got = budget.reprice(self.data, TABLE)
        self.assertEqual(got['readings'], [])

    def test_legacy_claude_reading_is_retained(self):
        legacy = dict(reading(0.5, 10.0, NOW), table=budget.table_id(TABLE))
        got = budget.reprice({'readings': [legacy], 'budgets': []}, TABLE)
        self.assertEqual(got['readings'], [legacy])

    def test_new_reading_is_stamped(self):
        created = budget.make_reading([self.direct], TABLE, 'codex', '7d', '50%', at=NOW.isoformat(), now=NOW)
        self.assertEqual(created['attribution_revision'], budget.ATTRIBUTION_REVISION)
        claude = rec('claude', self.start, turn='claude')
        created_claude = budget.make_reading([claude], TABLE, 'claude', '7d', '50%', at=NOW.isoformat(), now=NOW)
        self.assertEqual(created_claude['attribution_revision'], budget.ATTRIBUTION_REVISION)

    def test_quota_show_reprices_legacy_codex_without_rewriting_saved_reading(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'history.sqlite3'
            path = budget.path_for(db)
            budget.save(path, self.data)
            before = path.read_bytes()
            output = []
            budget.run(SimpleNamespace(quota='show', keep=1000, json=True), db,
                       lambda: [self.direct, self.inherited], lambda: TABLE, output.append)
            result = json.loads(output[0])
            expected = cost_of([self.direct, self.inherited])
            self.assertEqual(result['readings'][0]['cost_usd'], expected)
            self.assertEqual(result['derived'][0]['budget_usd'], expected / 0.5)
            self.assertEqual(result['readings'][0]['attribution_revision'], budget.ATTRIBUTION_REVISION)
            self.assertEqual(path.read_bytes(), before)


class AutomaticCli(unittest.TestCase):
    run_cli = Cli.run_cli

    def setUp(self):
        Cli.setUp(self)
        rows = [dict(ts='2026-10-02T08:00:00+00:00', session='s1', seven_day=dict(used_percent=10, resets_at=RESETS.isoformat())),
                dict(ts='2026-10-02T09:30:00+00:00', session='s1', seven_day=dict(used_percent=40, resets_at=RESETS.isoformat()))]
        (self.db.parent / 'claude-quota.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')

    def test_quota_show_lists_automatic_budgets_separately(self):
        with History(self.db) as h:
            spend = cost_of([r for r in h.records() if r['ts'].startswith('2026-10-02')])
        code, out, _ = self.run_cli('quota', 'show', '--json')
        shown = json.loads(out)
        self.assertEqual((code, shown['derived'], shown['readings']), (0, [], []))
        (got,) = shown['automatic']
        self.assertEqual((got['harness'], got['minutes'], got['source'], got['points']), ('claude', 10080, 'statusline', 1))
        self.assertAlmostEqual(got['budget_usd'], spend / 0.3)
        self.assertEqual((got['used'], got['not_used']), (False, 'not enough evidence yet (1 of 3 points)'))
        self.assertEqual((got['first_date'], got['date'], shown['automatic_skipped']), ('2026-10-02', '2026-10-02', {}))
        code, text, _ = self.run_cli('quota', 'show')
        self.assertIn('automatic budgets', text)
        self.assertIn('statusline, median of 1 point in 1 window', text)
        self.assertIn('NOT USED: not enough evidence yet (1 of 3 points)', text)
        self.assertFalse(budget.path_for(self.db).exists())  # computed, never stored
        self.assertEqual([p['quota_share'] for p in json.loads(self.run_cli('top', '-n', '5', '--json')[1])['prompts']], [None, None])  # one point backs no share

    def quota_file(self, *rows):
        lines = [dict(ts=ts, session='s1', seven_day=dict(used_percent=used, resets_at=due)) for ts, used, due in rows]
        (self.db.parent / 'claude-quota.jsonl').write_text('\n'.join(json.dumps(r) for r in lines) + '\n')

    def test_keep_reaches_the_automatic_derivation(self):
        a, b = '2026-10-05T09:00:00+00:00', '2026-10-12T09:00:00+00:00'
        self.quota_file(('2026-10-01T08:00:00+00:00', 10, a), ('2026-10-01T09:30:00+00:00', 40, a), ('2026-10-02T08:00:00+00:00', 10, b), ('2026-10-02T09:30:00+00:00', 40, b))
        full = json.loads(self.run_cli('quota', 'show', '--json')[1])['automatic'][0]
        self.assertEqual((full['points'], full['windows']), (2, 2))
        one = json.loads(self.run_cli('quota', 'show', '--json', '--keep', '1')[1])['automatic'][0]
        self.assertEqual((one['points'], one['windows']), (1, 1))

    def test_skipped_points_are_shown_without_any_budget(self):
        self.quota_file(('2026-10-05T08:00:00+00:00', 10, RESETS.isoformat()), ('2026-10-05T09:30:00+00:00', 40, RESETS.isoformat()))  # no requests in between
        text = self.run_cli('quota', 'show')[1]
        self.assertIn('no budget yet', text)
        self.assertIn('automatic points skipped: 1 little cost', text)
        self.assertNotIn('automatic budgets (', text)

    def enough_evidence(self):
        with History(self.db) as h:  # a third request, so that three points in two windows exist
            r = why.AttributionRecord(harness='claude', provider='anthropic', timestamp=datetime(2026, 10, 2, 9, 40, tzinfo=UTC), session_id='s1', call_id='c9', model=MODEL, effort=None, project='app',
                                      entrypoint='cli', thread_kind='main', agent='main', fresh_input=0, cache_read=0, cache_write=0, output=1_000_000, reasoning=0, turn_id='t9', turn_confidence='derived',
                                      raw_usage={'input_tokens': 0, 'output_tokens': 1_000_000, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0})
            h._insert(h.connection, _encode(normalize(r, 'm')))
            h.connection.commit()
        a, b = '2026-10-05T09:00:00+00:00', '2026-10-12T09:00:00+00:00'
        self.quota_file(('2026-10-01T08:00:00+00:00', 10, a), ('2026-10-01T09:30:00+00:00', 40, a), ('2026-10-02T08:00:00+00:00', 10, b), ('2026-10-02T09:30:00+00:00', 40, b),
                        ('2026-10-02T10:00:00+00:00', 70, b))

    def test_top_gives_old_claude_turns_an_auto_share_and_a_manual_budget_wins(self):
        self.enough_evidence()
        shown = json.loads(self.run_cli('quota', 'show', '--json')[1])['automatic'][0]
        self.assertEqual((shown['used'], shown['status'], shown['points'], shown['windows']), (True, 'used', 3, 2))
        code, out, _ = self.run_cli('top', '-n', '5', '--json')
        self.assertEqual(code, 0, out)
        labels = {p['quota_share']['label'] for p in json.loads(out)['prompts'] if p['quota_share']}
        self.assertEqual(labels, {'auto-calibrated'})
        self.run_cli('quota', 'set', '--harness', 'claude', '--window', '7d', '--budget-usd', '1000')
        shown = json.loads(self.run_cli('quota', 'show', '--json')[1])
        self.assertEqual((shown['automatic'][0]['status'], shown['automatic_turns_over_100_percent']), ('overridden', 0))
        self.assertIn('overridden by your calibration', self.run_cli('quota', 'show')[1])
        labels = {p['quota_share']['label'] for p in json.loads(self.run_cli('top', '-n', '5', '--json')[1])['prompts'] if p['quota_share']}
        self.assertEqual(labels, {'calibrated'})


class SecondQuotaShowTests(unittest.TestCase):
    """TOKEN-308: with an automatic budget the second run uses the cache and must answer like the first (and never write over the database)."""
    NOW = datetime.now(UTC).replace(microsecond=0)
    D = timedelta(days=1)
    CODEX = ['--harness', 'codex', '--window', '7d', '--used', '7%']

    def usd(self, x, harness='codex'):
        unit = cost_of([rec('u', self.NOW, harness=harness)])
        return round(1_000_000 * x / unit)

    def run_twice(self, recs, args, dbname='h.sqlite3', setup=None, warm=False, expect=0):
        outs = []
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db = tmp / dbname
            recs = list(recs)
            t = self.NOW - 60 * self.D  # data that gives an automatic Claude budget, 60 days back, in its own session
            due = (t + 3 * self.D).isoformat()
            recs += [rec(f'z{i}', t + timedelta(minutes=10 * i), session='zz', turn=f'z{i}') for i in range(1, 6)]
            q = tmp / 'claude-quota.jsonl'
            q.write_text('\n'.join(json.dumps(dict(ts=(t + timedelta(minutes=m)).isoformat(), session='zz', five_hour=None, seven_day=dict(used_percent=u, resets_at=due)))
                                   for m, u in ((11, 10), (55, 40))) + '\n')
            q.chmod(0o600)
            with History(db) as h:
                for r in recs:
                    h._insert(h.connection, _encode(r))
                h.connection.commit()
            if setup:
                setup(db)
            import tokenatlas.__main__ as cli
            real, self.full_reads, self.event_reads = cli._plan_history, [], []
            frozen = datetime.now(UTC)  # one cache hour for every run, whatever the clock does between them

            class Frozen(datetime):
                @classmethod
                def now(cls, tz=None):
                    return frozen if tz else frozen.replace(tzinfo=None)
            real_events = History.limit_events
            for i in range(3 if warm else 2):
                shown = args if (i or not warm) else []
                out, err = io.StringIO(), io.StringIO()
                reads, events = [], []
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.dict(os.environ, {'HOME': str(tmp), 'XDG_STATE_HOME': str(tmp / 'xdg')}), \
                        patch.object(cli, '_plan_history', lambda h, _r=reads: (_r.append(1), real(h))[1]), patch.object(cli, 'datetime', Frozen), \
                        patch.object(History, 'limit_events', lambda h, _e=events: (_e.append(1), real_events(h))[1]):
                    try:
                        code = main(['--db', str(db), 'quota', 'show', *shown, '--json'])
                    except SystemExit as exc:
                        code = exc.code
                self.full_reads.append(len(reads))
                self.event_reads.append(len(events))
                outs.append((code, out.getvalue(), err.getvalue()))
            head = db.read_bytes()[:16]
            cached = budget.cache_path_for(db).is_file() and budget.cache_path_for(db) != db
        if warm:  # a plain `quota show` first warms the cache; the two comparisons after it are what is compared
            outs, self.full_reads, self.event_reads = outs[1:], self.full_reads[1:], self.event_reads[1:]
        self.assertEqual(outs[0][0], expect, outs[0])
        if db.name != budget.CACHE_FILE:
            self.assertTrue(cached, 'run 1 must write the cache, or run 2 is not a cache hit')
        if expect == 0:
            self.assertEqual(json.loads(outs[0][1])['automatic'] != [], True, 'the history must give an automatic budget, or the cache is not used')
        return outs, head

    def assertSame(self, outs, expect=0):
        self.assertEqual(outs[1][0], expect, outs[1])
        if expect:
            self.assertEqual(outs[0][1:], outs[1][1:])  # the same usage error both times
            return
        def stable(x):  # the time the command ran is not part of the answer
            if isinstance(x, dict):
                return {k: stable(v) for k, v in x.items() if k not in ('taken_at', 'set_at')}
            return [stable(v) for v in x] if isinstance(x, list) else x
        self.assertEqual(stable(json.loads(outs[0][1])), stable(json.loads(outs[1][1])))

    def test_the_last_known_codex_plan_comes_from_an_older_entry(self):
        outs, _ = self.run_twice([rec('p', self.NOW - 10 * self.D, harness='codex')], self.CODEX)
        self.assertSame(outs)

    def test_an_entry_without_a_plan_inherits_one_from_an_older_entry(self):
        recs = [rec('p', self.NOW - 10 * self.D, harness='codex', out=1000), rec('n', self.NOW - timedelta(hours=2), harness='codex', plan=None, out=self.usd(30))]
        outs, _ = self.run_twice(recs, self.CODEX + ['--plan', 'pro'])
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 30.0, places=1)

    def test_resets_with_a_rolling_codex_window(self):
        recs = [rec('s', datetime(2026, 9, 30, 12, tzinfo=UTC), harness='codex', out=self.usd(30))]
        outs, _ = self.run_twice(recs, self.CODEX + ['--plan', 'pro', '--at', '2026-10-03T12:00:00Z', '--resets', '2026-10-09T12:00:00Z'])
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 30.0, places=1)

    def test_a_calibration_made_with_an_older_price_table(self):
        def older(db):
            budget.add_reading(budget.path_for(db), dict(reading(0.5, 5.0, self.NOW - 10 * self.D), table='older-table', plan=None, excluded_requests=0))
        outs, _ = self.run_twice([rec('c', self.NOW - 11 * self.D, out=self.usd(10, 'claude'))], ['--used', '7%', '--keep', '1000'], setup=older)
        self.assertSame(outs)

    def test_the_cache_never_overwrites_a_database_named_like_it(self):
        outs, head = self.run_twice([rec('c', self.NOW - self.D)], [], dbname=budget.CACHE_FILE)
        self.assertSame(outs)
        self.assertTrue(head.startswith(b'SQLite format 3'))

    @unittest.skipIf(os.name == 'nt', 'symlinks')
    def test_a_symlink_loop_at_the_cache_path_does_not_stop_quota_show(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'h.sqlite3'
            with History(db) as h:
                h._insert(h.connection, _encode(rec('c', self.NOW - self.D)))
                h.connection.commit()
            (Path(tmp) / budget.CACHE_FILE).symlink_to(budget.CACHE_FILE)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), patch.dict(os.environ, {'HOME': tmp, 'XDG_STATE_HOME': str(Path(tmp) / 'xdg')}):
                self.assertEqual(main(['--db', str(db), 'quota', 'show', '--json']), 0)

    CLAUDE = ['--harness', 'claude', '--window', '7d', '--used', '30%']

    def test_a_plain_quota_show_first_does_not_change_the_comparisons_after_it(self):
        recs = [rec('p', self.NOW - 10 * self.D, harness='codex', out=1000), rec('n', self.NOW - timedelta(hours=2), harness='codex', plan=None, out=self.usd(30))]
        outs, _ = self.run_twice(recs, self.CODEX + ['--plan', 'pro'], warm=True)
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[0][1])['gap']['cost_seen_usd'], 30.0, places=1)

    def test_a_claude_comparison_with_nothing_to_reprice_reads_only_its_window_and_answers_the_same(self):
        # TOKEN-309: rows far outside the window change nothing for Claude, so the cached run need not decode the whole history.
        recs = [rec('in', self.NOW - timedelta(hours=3), out=self.usd(12, 'claude')), rec('old', self.NOW - 20 * self.D, out=self.usd(50, 'claude'))]
        outs, _ = self.run_twice(recs, self.CLAUDE)
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 12.0, places=1)
        self.assertEqual((self.full_reads[0] > 0, self.full_reads[1]), (True, 0))
        self.assertEqual(self.event_reads[1], 0)  # no limit events are decoded either

    def test_a_plan_inherited_from_just_before_the_window_conflicts_with_a_plan_inside_it(self):
        # N2: a plan-less entry just inside the window inherits `pro` from the entry just before it, and `plus` is inside the window too: two plans, so the
        # usage error "several Codex plans", the same both times. A read that starts at the window would lose the `pro` row and answer instead.
        start = self.NOW - 7 * self.D
        recs = [rec('pro', start - timedelta(minutes=1), harness='codex', plan='pro', out=self.usd(20)), rec('none', start + timedelta(minutes=1), harness='codex', plan=None, out=self.usd(30)),
                rec('plus', start + timedelta(hours=2), harness='codex', plan='plus', out=self.usd(5))]
        outs, _ = self.run_twice(recs, self.CODEX, expect=2, warm=True)
        self.assertSame(outs, expect=2)
        self.assertIn('several Codex plans were active', outs[1][2])

    def test_a_plan_known_only_from_an_entry_after_at_still_counts_for_the_entry_before_it(self):
        # N3: the only plan entry is 2 h after --at; the plan-less entry before --at takes its plan, and its $30 is seen on both runs.
        at = self.NOW - 3 * self.D
        recs = [rec('none', at - timedelta(hours=1), harness='codex', plan=None, out=self.usd(30)), rec('later', at + timedelta(hours=2), harness='codex', plan='pro', out=self.usd(5))]
        outs, _ = self.run_twice(recs, self.CODEX + ['--at', at.isoformat()])
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 30.0, places=1)

    def test_a_vendor_meter_older_than_the_window_is_still_found(self):
        # N5: the latest Codex meter reading is 9 days old, outside the 7-day window, and still shows as `gap.vendor_meter` on the cached run.
        old = dict(rec('m', self.NOW - 9 * self.D, harness='codex', plan='pro', out=self.usd(1)),
                   quota={'limit_id': 'codex', 'plan_type': 'pro', 'reached': None, 'windows': [{'slot': 'secondary', 'minutes': 10080, 'used_percent': 55.0, 'resets_at': (self.NOW + self.D).isoformat()}]})
        recs = [old, rec('in', self.NOW - timedelta(hours=2), harness='codex', plan='pro', out=self.usd(8))]
        outs, _ = self.run_twice(recs, self.CODEX + ['--plan', 'pro'])
        self.assertSame(outs)
        meter = json.loads(outs[1][1])['gap']['vendor_meter']
        self.assertEqual((meter['used_percent'], meter['state']), (55.0, 'last_known'))

    def test_a_claude_window_with_resets_and_boundary_rows_matches_the_full_read(self):
        resets = (self.NOW + 2 * self.D).replace(microsecond=0)
        start = resets - 7 * self.D
        recs = [rec('before', start - timedelta(minutes=10), out=self.usd(40, 'claude')), rec('first', start + timedelta(minutes=1), out=self.usd(5, 'claude')),
                rec('mid', self.NOW - self.D, out=self.usd(7, 'claude')), rec('after', self.NOW + timedelta(minutes=10), out=self.usd(90, 'claude'))]
        args = self.CLAUDE + ['--resets', resets.isoformat(), '--at', self.NOW.isoformat()]
        outs, _ = self.run_twice(recs, args)
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 12.0, places=1)
        self.assertEqual(self.full_reads[1], 0)

    def test_a_claude_5h_window_matches_the_full_read(self):
        recs = [rec('in', self.NOW - timedelta(hours=1), out=self.usd(4, 'claude')), rec('out', self.NOW - timedelta(hours=6), out=self.usd(60, 'claude'))]
        outs, _ = self.run_twice(recs, ['--harness', 'claude', '--window', '5h', '--used', '30%'])
        self.assertSame(outs)
        self.assertAlmostEqual(json.loads(outs[1][1])['gap']['cost_seen_usd'], 4.0, places=1)
        self.assertEqual(self.full_reads[1], 0)

    def test_an_extreme_time_falls_back_to_the_full_read_instead_of_failing(self):
        outs, _ = self.run_twice([rec('in', self.NOW - timedelta(hours=3), out=self.usd(12, 'claude'))], self.CLAUDE + ['--at', '9999-12-31T23:58:00+00:00'])
        self.assertSame(outs)
        self.assertGreater(self.full_reads[1], 0)

    def test_run_chooses_the_window_read_from_the_readings_it_reprices(self):
        from types import SimpleNamespace
        args = SimpleNamespace(quota='show', keep=1000, json=True, used='30%', harness='claude', window='7d', resets=None, at=None, plan=None, bucket=None)
        for stored, expected in (([], 'window'), ([dict(reading(0.5, 5.0, NOW), table='older-table')], 'full')):
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / 'h.sqlite3'
                budget.save(budget.path_for(db), dict(readings=stored, budgets=[]))
                used = []
                budget.run(args, db, lambda: used.append('full') or [], lambda: TABLE, lambda text: None, window_records_fn=lambda: used.append('window') or [])
                self.assertEqual(set(used), {expected})

    def test_window_read_is_enough_only_for_claude_without_stale_readings(self):
        tid = budget.table_id(TABLE)
        fresh = dict(reading(0.5, 5.0, NOW), table=tid)
        codex_ok = dict(reading(0.5, 5.0, NOW, harness='codex'), table=tid, attribution_revision=budget.ATTRIBUTION_REVISION)
        codex_old = dict(reading(0.5, 5.0, NOW, harness='codex'), table=tid)
        self.assertTrue(budget.window_read_is_enough(dict(readings=[fresh, codex_ok, 'junk']), TABLE, 'claude'))
        self.assertFalse(budget.window_read_is_enough(dict(readings=[reading(0.5, 5.0, NOW)]), TABLE, 'claude'))  # no table key
        self.assertFalse(budget.window_read_is_enough(dict(readings=[codex_old]), TABLE, 'claude'))
        self.assertFalse(budget.window_read_is_enough(dict(readings=[]), TABLE, 'codex'))

    def test_a_claude_comparison_with_a_reading_from_another_price_table_reads_everything(self):
        def older(db):
            budget.add_reading(budget.path_for(db), dict(reading(0.5, 5.0, self.NOW - 10 * self.D), table='older-table', plan=None, excluded_requests=0))
        outs, _ = self.run_twice([rec('in', self.NOW - timedelta(hours=3), out=self.usd(12, 'claude')), rec('c', self.NOW - 11 * self.D, out=self.usd(10, 'claude'))], self.CLAUDE, setup=older)
        self.assertSame(outs)
        self.assertGreater(self.full_reads[1], 0)
        self.assertEqual(json.loads(outs[1][1])['gap']['budget_usd'], 20.0)

    def test_a_codex_comparison_always_reads_everything(self):
        outs, _ = self.run_twice([rec('p', self.NOW - 10 * self.D, harness='codex')], self.CODEX)
        self.assertSame(outs)
        self.assertGreater(self.full_reads[1], 0)

    def test_a_stale_codex_reading_makes_even_a_claude_comparison_read_everything(self):
        def stale(db):
            budget.add_reading(budget.path_for(db), dict(reading(0.5, 5.0, self.NOW - 3 * self.D, minutes=10080, harness='codex'), table=budget.table_id(TABLE), plan='pro', excluded_requests=0))
        outs, _ = self.run_twice([rec('p', self.NOW - 10 * self.D, harness='codex'), rec('in', self.NOW - timedelta(hours=3), out=self.usd(12, 'claude'))], self.CLAUDE, setup=stale)
        self.assertSame(outs)
        self.assertGreater(self.full_reads[1], 0)


class AutoBudgetCacheTests(unittest.TestCase):
    def test_auto_cache_roundtrip_key_invalidation_mode_and_symlink(self):
        import os
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'quota-auto-cache.json'
            key = ('/db', 42, 'tok', [10, 20], None, 'tbl', 8, '2026-12-21T18')
            auto = {('claude', 10080, None): {'budget_usd': 595.98, 'used': True, 'spread': [358.5, 815.0]}}
            budget.save_auto_cache(p, key, auto, {'ambiguous': 3}, 1)
            if os.name != 'nt':
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertEqual(budget.load_auto_cache(p, key), (auto, {'ambiguous': 3}, 1))
            # Key mismatch (e.g. new history revision) returns None
            self.assertIsNone(budget.load_auto_cache(p, ('/db', 43, 'tok', [10, 20], None, 'tbl', 8, '2026-12-21T18')))
            if os.name != 'nt':
                link = Path(tmp) / 'link.json'
                link.symlink_to(p)
                self.assertIsNone(budget.load_auto_cache(link, key))


class CodexVendorMeterAndBreakdownTests(unittest.TestCase):
    def test_codex_gap_without_budget_uses_vendor_meter_and_shows_gap_pp(self):
        reading = dict(harness='codex', minutes=10080, used=0.64, cost_usd=12.5,
                       unpriced_requests=0, excluded_requests=0, approximate=False, plan='team')
        vm = dict(used_percent=61.0, resets_at='2026-10-10T12:00:00+00:00',
                  observed_at='2026-10-03T11:50:00+00:00', state='current', plan_type='team')
        g = budget.gap(reading, {}, {}, vendor_meter=vm)
        self.assertIsNone(g['budget_usd'])
        self.assertEqual(g['vendor_meter'], {
            'used_percent': 61.0,
            'resets_at': '2026-10-10T12:00:00+00:00',
            'observed_at': '2026-10-03T11:50:00+00:00',
            'state': 'current',
            'plan_type': 'team',
            'gap_pp': 3.0,
        })
        text = budget.render_gap(g)
        self.assertIn('latest vendor meter in logs: 61% used', text)
        self.assertIn('UI shows 64% (gap +3 pp, e.g. ChatGPT web or other devices)', text)
        self.assertNotIn('no budget to compare with yet', text)

    def test_render_gap_surfaces_last_known_state_and_observed_at(self):
        reading = dict(harness='codex', minutes=10080, used=0.64, cost_usd=12.5,
                       unpriced_requests=0, excluded_requests=0, approximate=False, plan='team')
        vm = dict(used_percent=61.0, resets_at='2026-10-10T12:00:00+00:00',
                  observed_at='2026-10-03T10:00:00+00:00', state='last_known', plan_type='team')
        g = budget.gap(reading, {}, {}, vendor_meter=vm)
        text = budget.render_gap(g)
        self.assertIn('last known', text)
        self.assertIn('observed 2026-10-03T10:00:00+00:00', text)
        self.assertIn('UI shows 64% (gap +3 pp', text)

    def test_latest_vendor_meter_filters_and_handles_awaiting(self):
        rows = [
            dict(harness='codex', account=None, plan_type='team', minutes=10080, used_percent=50.0,
                 resets_at='2026-10-10T12:00:00+00:00', observed_at='2026-10-03T10:00:00+00:00'),
            dict(harness='codex', account=None, plan_type='team', minutes=10080, used_percent=61.0,
                 resets_at='2026-10-10T12:00:00+00:00', observed_at='2026-10-03T11:50:00+00:00'),
            dict(harness='codex', account=None, plan_type='plus', minutes=10080, used_percent=10.0,
                 resets_at='2026-10-10T12:00:00+00:00', observed_at='2026-10-03T11:55:00+00:00'),
            dict(harness='codex', account=None, plan_type='expired', minutes=10080, used_percent=99.0,
                 resets_at='2026-10-01T00:00:00+00:00', observed_at='2026-09-30T12:00:00+00:00'),
            dict(harness='antigravity', account='gemini', plan_type=None, minutes=300, used_percent=25.0,
                 resets_at='2026-10-03T16:00:00+00:00', observed_at='2026-10-03T11:50:00+00:00'),
            dict(harness='antigravity', account='third_party', plan_type=None, minutes=300, used_percent=75.0,
                 resets_at='2026-10-03T16:00:00+00:00', observed_at='2026-10-03T11:55:00+00:00'),
        ]
        got = budget.latest_vendor_meter(rows, 'codex', 10080, plan='team', now=NOW)
        self.assertEqual((got['used_percent'], got['state'], got['plan_type']), (61.0, 'current', 'team'))
        exp = budget.latest_vendor_meter(rows, 'codex', 10080, plan='expired', now=NOW)
        self.assertEqual((exp['used_percent'], exp['state']), (None, 'awaiting'))
        # Antigravity without bucket must return None instead of mixing buckets
        self.assertIsNone(budget.latest_vendor_meter(rows, 'antigravity', 300, bucket=None, now=NOW))
        ag_gem = budget.latest_vendor_meter(rows, 'antigravity', 300, bucket='gemini', now=NOW)
        self.assertEqual(ag_gem['used_percent'], 25.0)

    def test_compare_reports_unpriced_models_and_unknown_plan_breakdown(self):
        known = rec('k1', NOW - timedelta(hours=1), harness='codex', plan='team')
        unpriced = dict(rec('u1', NOW - timedelta(hours=2), harness='codex', plan='team'), model='gpt-unpriced-x')
        no_plan = dict(rec('n1', NOW - timedelta(hours=3), harness='codex', plan=None), model='gpt-mystery', quota=None)
        no_plan2 = dict(rec('n2', NOW - timedelta(hours=4), harness='codex', plan=None), model='gpt-mystery', quota=None)
        r = budget.make_reading([known, unpriced, no_plan, no_plan2], TABLE, 'codex', '7d', '40%', at=NOW.isoformat(), now=NOW, compare=True)
        self.assertEqual(r['unpriced_requests'], 1)
        self.assertEqual(r['unpriced_models'], {'gpt-unpriced-x': 1})
        self.assertEqual(r['excluded_requests'], 2)
        self.assertEqual(r['excluded_summary'], {'unknown_plan': 2, 'models': {'gpt-mystery': 2}})
        g = budget.gap(r, {}, {})
        text = budget.render_gap(g)
        self.assertIn('unpriced by model: gpt-unpriced-x (1)', text)
        self.assertIn('unknown plan by model: gpt-mystery (2)', text)


class AntigravityQuotaCompareTests(unittest.TestCase):
    def _ag_rec(self, id, when, provider, model, out=1_000_000):
        return dict(id=id, ts=when.isoformat(), harness='antigravity', provider=provider, machine='m',
                    session='ag1', turn_id=id, thread_kind='main', agent='main', model=model,
                    complete=True, id_synthetic=False, effort=None, origin=None,
                    turn_confidence='observed', parent_session=None, project_id=None, project_label=None,
                    cwd=None, warnings=[], sources=[], raw_usage={}, tariff=None, quota=None,
                    tokens=dict(fresh_input=0, cache_read=0, cache_write=0, output=out, reasoning=0))

    def test_bucket_filtering_and_validation(self):
        gem = self._ag_rec('g1', NOW - timedelta(hours=1), 'google', 'gemini-4-hydrogen')
        tp = self._ag_rec('t1', NOW - timedelta(hours=1), 'anthropic', MODEL)
        old_gem = self._ag_rec('g0', NOW - timedelta(hours=10), 'google', 'gemini-4-hydrogen')
        rg = budget.make_reading([gem, tp, old_gem], TABLE, 'antigravity', '5h', '30%', at=NOW.isoformat(), now=NOW, compare=True, bucket='gemini')
        rt = budget.make_reading([gem, tp, old_gem], TABLE, 'antigravity', '5h', '50%', at=NOW.isoformat(), now=NOW, compare=True, bucket='third_party')
        self.assertEqual((rg['bucket'], rg['approximate']), ('gemini', True))
        self.assertAlmostEqual(rg['cost_usd'], prompts._cost(gem, TABLE))
        self.assertAlmostEqual(rt['cost_usd'], prompts._cost(tp, TABLE))
        # Anchored with --resets
        ra = budget.make_reading([gem, old_gem], TABLE, 'antigravity', '5h', '30%',
                                 resets=(NOW + timedelta(hours=2)).isoformat(), at=NOW.isoformat(), now=NOW, compare=True, bucket='gemini')
        self.assertFalse(ra['approximate'])
        # Validation
        with self.assertRaisesRegex(ValueError, '--bucket is only valid with --harness antigravity'):
            budget.make_reading([gem], TABLE, 'codex', '5h', '30%', at=NOW.isoformat(), now=NOW, compare=True, bucket='gemini')
        with self.assertRaisesRegex(ValueError, 'must be one of'):
            budget.make_reading([gem], TABLE, 'antigravity', '5h', '30%', at=NOW.isoformat(), now=NOW, compare=True, bucket='other')
        with self.assertRaisesRegex(ValueError, 'must be one of'):
            budget.make_reading([gem], TABLE, 'antigravity', '5h', '30%', at=NOW.isoformat(), now=NOW, compare=False, bucket='gemini')

    def test_cli_quota_show_used_antigravity_bucket_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'history.sqlite3'
            gem = self._ag_rec('g1', NOW - timedelta(hours=1), 'google', 'gemini-4-hydrogen')
            tp = self._ag_rec('t1', NOW - timedelta(hours=1), 'anthropic', MODEL)
            with History(db) as h:
                h._insert(h.connection, _encode(gem))
                h._insert(h.connection, _encode(tp))
                h.connection.commit()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                code = main(['--db', str(db), 'quota', 'show', '--used', '35%', '--harness', 'antigravity',
                             '--bucket', 'gemini', '--window', '5h', '--at', NOW.isoformat(), '--json'])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data['gap']['harness'], 'antigravity')
            self.assertEqual(data['gap']['bucket'], 'gemini')
            self.assertAlmostEqual(data['gap']['cost_seen_usd'], prompts._cost(gem, TABLE))
            self.assertFalse(budget.path_for(db).exists())

    def test_calibrate_set_forget_reject_antigravity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / budget.FILE
            with self.assertRaisesRegex(ValueError, 'must be one of'):
                budget.make_reading([], TABLE, 'antigravity', '5h', '30%', at=NOW.isoformat(), now=NOW, compare=False)
            with self.assertRaisesRegex(ValueError, 'must be one of'):
                budget.set_budget(path, 'antigravity', '5h', 50.0, NOW)
            with self.assertRaisesRegex(ValueError, 'must be one of'):
                budget.forget(path, 'antigravity', '5h')


class DesktopAutoBudgetTests(unittest.TestCase):
    def test_read_claude_desktop_reads_only_unanchored_desktop_rows(self):
        from tokenatlas import quota_share
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'claude-quota.jsonl'
            rows = [
                {'ts': '2026-12-20T10:00:00+00:00', 'source': 'claude-desktop',
                 'five_hour': {'used_percent': 10.0, 'resets_at': None},
                 'seven_day': {'used_percent': 20.0, 'resets_at': None}},
                {'ts': '2026-12-20T11:00:00+00:00', 'source': 'statusline',
                 'five_hour': {'used_percent': 15.0, 'resets_at': '2026-12-20T15:00:00+00:00'}},
                {'ts': '2026-12-20T12:00:00+00:00', 'source': 'claude-desktop',
                 'five_hour': {'used_percent': 25.0, 'resets_at': '2026-12-20T15:00:00+00:00'},
                 'seven_day': {'used_percent': 30.0, 'resets_at': None}},
            ]
            p.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            got = quota_share.read_claude_desktop(p)
            self.assertEqual(len(got), 2)
            self.assertEqual(got[0][2], ((300, 10.0), (10080, 20.0)))
            self.assertEqual(got[1][2], ((10080, 30.0),))
            strict, bad = quota_share.read_claude(p)
            self.assertEqual(bad, 0)
            self.assertEqual(len(strict), 2)  # desktop row with resets_at=None skipped by strict reader

    def test_auto_points_derives_from_desktop_readings_and_respects_resets(self):
        from datetime import datetime, timedelta, timezone
        from tokenatlas import pricing
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)
        t2 = t0 + timedelta(hours=2)
        t3 = t0 + timedelta(hours=3)
        # Load real prices.json to also verify claude-opus-5-6 and claude-sonnet-5-6 are priced.
        real_table = pricing.load_prices()
        r_opus = rec('claude', t0 + timedelta(minutes=30))
        r_opus.update(provider='anthropic', model='claude-opus-5-6',
                      tokens={'fresh_input': 1_000_000, 'cache_write': 0, 'cache_read': 0, 'output': 200_000})
        r_sonnet = rec('claude', t0 + timedelta(hours=1, minutes=30))
        r_sonnet.update(provider='anthropic', model='claude-sonnet-5-6',
                        tokens={'fresh_input': 1_000_000, 'cache_write': 0, 'cache_read': 0, 'output': 200_000})
        desktop = [
            (t0, t0.isoformat(), [(10080, 10.0)]),
            (t1, t1.isoformat(), [(10080, 20.0)]),  # +10%, $8.00 opus-5-6 -> $80
            (t2, t2.isoformat(), [(10080, 30.0)]),  # +10%, $4.00 sonnet-5-6 -> $40
            (t3, t3.isoformat(), [(10080, 5.0)]),   # reset: must not emit a point
        ]
        pts, skipped = budget.auto_points([r_opus, r_sonnet], [], [], real_table, desktop_readings=desktop)
        self.assertEqual(skipped, {})
        self.assertEqual(len(pts), 2)
        self.assertAlmostEqual(pts[0]['cost'], 8.0)
        self.assertAlmostEqual(pts[0]['usd'], 80.0)
        self.assertAlmostEqual(pts[1]['cost'], 4.0)
        self.assertAlmostEqual(pts[1]['usd'], 40.0)
        self.assertEqual(pts[0]['window_end'], pts[1]['window_end'])

    def test_auto_points_skips_desktop_pair_crossing_known_statusline_reset(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=2)
        due = t0 + timedelta(hours=1)
        r = rec('claude', t0 + timedelta(minutes=30))
        snap = dict(harness='claude', account='claude', window=(10080, due.isoformat()),
                    key=('claude', 'claude', 10080, due.isoformat(), None, 0, 's1'),
                    t=t0 - timedelta(minutes=10), used_percent=50.0, straggler=False)
        desktop = [
            (t0, t0.isoformat(), [(10080, 10.0)]),
            (t1, t1.isoformat(), [(10080, 25.0)]),
        ]
        pts, _ = budget.auto_points([r], [], [snap], TABLE, desktop_readings=desktop)
        self.assertEqual(pts, [])

    def test_auto_points_skips_desktop_pair_exceeding_max_gap(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=2)  # exceeds 1h DESKTOP_MAX_GAP for 5h window
        r = rec('claude', t0 + timedelta(minutes=30))
        desktop = [
            (t0, t0.isoformat(), [(300, 60.0)]),
            (t1, t1.isoformat(), [(300, 70.0)]),
        ]
        pts, _ = budget.auto_points([r], [], [], TABLE, desktop_readings=desktop)
        self.assertEqual(pts, [])

    def test_auto_points_snaps_desktop_window_end_and_skips_statusline_overlap(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)
        due = t0 + timedelta(days=3)
        r_ov = rec('claude', t0 + timedelta(minutes=30))
        r_ok = rec('claude', t1 + timedelta(minutes=30))
        snaps = [
            dict(harness='claude', account='claude', window=(10080, due.isoformat()),
                 key=('claude', 'claude', 10080, due.isoformat(), None, 0, 's1'),
                 t=t0, used_percent=10.0, straggler=False),
            dict(harness='claude', account='claude', window=(10080, due.isoformat()),
                 key=('claude', 'claude', 10080, due.isoformat(), None, 0, 's1'),
                 t=t1, used_percent=20.0, straggler=False),
        ]
        desktop = [
            (t0, t0.isoformat(), [(10080, 10.0)]),
            (t1, t1.isoformat(), [(10080, 20.0)]),  # overlaps statusline [t0, t1]: must NOT double count
            (t1 + timedelta(hours=1), (t1 + timedelta(hours=1)).isoformat(), [(10080, 30.0)]),  # non-overlapping: snaps to due
        ]
        pts, _ = budget.auto_points([r_ov, r_ok], [], snaps, TABLE, desktop_readings=desktop)
        self.assertEqual(len(pts), 2)
        self.assertEqual(pts[0]['at'], t1)  # statusline point
        self.assertEqual(pts[1]['at'], t1 + timedelta(hours=1))  # desktop point
        self.assertEqual(pts[1]['window_end'], due)

    def test_auto_points_desktop_split_account_skipped_as_ambiguous(self):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)
        due = t0 + timedelta(days=3)
        snaps = [
            dict(harness='claude', account='claude', window=(10080, due.isoformat()),
                 key=('claude', 'claude', 10080, due.isoformat(), None, 0, 's1'),
                 t=t0, used_percent=10.0, straggler=False),
            dict(harness='claude', account='claude', window=(10080, due.isoformat()),
                 key=('claude', 'claude', 10080, due.isoformat(), None, 1, 's1'),
                 t=t0, used_percent=30.0, straggler=False),
        ]
        desktop = [
            (t0, t0.isoformat(), [(10080, 10.0)]),
            (t1, t1.isoformat(), [(10080, 25.0)]),
        ]
        pts, skipped = budget.auto_points([rec('claude', t0 + timedelta(minutes=20))], [], snaps, TABLE, desktop_readings=desktop)
        self.assertEqual(pts, [])
        self.assertGreaterEqual(skipped.get('ambiguous', 0), 1)

    def test_derive_auto_trims_isolated_statusline_and_hit_outliers_but_keeps_plan_change(self):
        from datetime import datetime, timedelta, timezone
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        def pt(day, usd, src='statusline', win_day=None):
            t = base + timedelta(days=day)
            return dict(harness='claude', minutes=10080, plan=None, source=src,
                        usd=usd, cost=usd * 0.1, percent=10.0, at=t,
                        window_end=base + timedelta(days=day + 1 if win_day is None else win_day))
        # Realistic Magnus-like weekly spread: 12/15-like tight cluster plus cloud-blind low and reset-skewed high in same window.
        points = [pt(0, 550, win_day=3), pt(1, 590, win_day=3), pt(2, 610, win_day=3),
                  pt(7, 460, win_day=10), pt(8, 46.32, win_day=10), pt(9, 2135.02, win_day=10)]
        res = budget.derive_auto(points)
        entry = res[('claude', 10080, None)]
        self.assertTrue(entry['used'])
        self.assertEqual(entry['points'], 4)
        self.assertEqual(entry['excluded_outliers']['count'], 2)
        self.assertLessEqual(entry['spread'][1] / entry['spread'][0], budget.AUTO_MAX_SPREAD)
        # Single newer low limit_hit (e.g. cloud-blind Dec 18 $6.73) is trimmed when >= 6 points exist.
        hit_pts = [pt(0, 80, 'limit_hit'), pt(1, 75), pt(2, 90), pt(3, 85), pt(4, 70), pt(7, 6.73, 'limit_hit')]
        hit_entry = budget.derive_auto(hit_pts)[('claude', 10080, None)]
        self.assertTrue(hit_entry['used'])
        self.assertEqual(hit_entry['excluded_outliers']['count'], 1)
        # Real plan change persisting for >= AUTO_MIN_WINDOWS newer windows must NOT be trimmed.
        plan_change = [pt(0, 500), pt(1, 520), pt(2, 510), pt(3, 505), pt(10, 90), pt(17, 95)]
        pc_entry = budget.derive_auto(plan_change)[('claude', 10080, None)]
        self.assertFalse(pc_entry['used'])
        self.assertIn('points disagree', pc_entry['not_used'])

    def test_derive_auto_respects_min_points_share_upgrade_and_renders_outliers(self):
        from datetime import datetime, timedelta, timezone
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        def pt(day, usd, win_day=None):
            t = base + timedelta(days=day)
            return dict(harness='claude', minutes=10080, plan=None, source='statusline',
                        usd=usd, cost=usd * 0.1, percent=10.0, at=t,
                        window_end=base + timedelta(days=day + 1 if win_day is None else win_day))
        # 5 points (< AUTO_TRIM_MIN_POINTS = 6) must NOT be trimmed.
        five = [pt(0, 500), pt(1, 510), pt(2, 520), pt(3, 505), pt(4, 45)]
        self.assertFalse(budget.derive_auto(five)[('claude', 10080, None)]['used'])
        # Real upgrade (2 newer high windows) must NOT be trimmed.
        upgrade = [pt(0, 100), pt(1, 105), pt(2, 110), pt(3, 98), pt(10, 500), pt(17, 520)]
        self.assertFalse(budget.derive_auto(upgrade)[('claude', 10080, None)]['used'])
        # Band edges med/2 and 2*med are kept inclusive.
        edges = [pt(0, 100), pt(1, 100), pt(2, 100), pt(3, 50), pt(4, 200), pt(5, 500, win_day=5)]
        edge_auto = budget.derive_auto(edges)
        edge_entry = edge_auto[('claude', 10080, None)]
        self.assertTrue(edge_entry['used'])
        self.assertEqual(edge_entry['points'], 5)
        self.assertEqual(edge_entry['excluded_outliers'], {'count': 1, 'min_usd': 500.0, 'max_usd': 500.0})
        rendered = budget.render({'readings': [], 'budgets': []}, {}, base + timedelta(days=6), 8, edge_auto)
        self.assertIn('1 outlier $500.00 excluded', rendered)


if __name__ == '__main__':
    unittest.main()
