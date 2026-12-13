import json

from test_fresh_report import Base
from test_plans_cli import PRICES, PlansCli, row


class UsageTrendCli(Base):
    insert = PlansCli.insert

    def usage(self, *args):
        return self.run_cli('usage', '--prices', str(self.prices), '--start', '2026-09-01T00:00:00+00:00', '--end', '2026-10-01T00:00:00+00:00', '--timezone', 'UTC', *args)

    def setUp(self):
        super().setUp()
        self.state.mkdir(parents=True, exist_ok=True)
        self.prices = self.state / 'prices.json'
        self.prices.write_text(json.dumps(PRICES))
        self.insert([row('a', '2026-09-03T10:00:00+00:00', 't1'), row('b', '2026-09-04T10:00:00+00:00', 't2', session='s2')])

    def test_by_day_adds_trend_to_json_and_text(self):
        code, out, err = self.usage('--by', 'day', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual([b['bucket'] for b in json.loads(out)['trend']['buckets']], ['2026-09-03', '2026-09-04'])
        code, out, err = self.usage('--by', 'week')
        self.assertEqual(code, 0, err)
        self.assertIn('per week', out)

    def test_plan_price_roundtrip_and_value_section(self):
        self.assertEqual(self.run_cli('plan', 'price', 'set', '--harness', 'codex', '1.5')[0], 0)
        code, out, err = self.run_cli('plan', 'show', '--json')
        self.assertEqual(json.loads(out)['plan_prices'], {'codex': 1.5})
        code, out, err = self.usage('--json')
        self.assertEqual(code, 0, err)
        value = json.loads(out)['plan_value']['rows'][0]
        self.assertEqual((value['harness'], value['month']), ('codex', '2026-09'))
        self.assertAlmostEqual(value['value'], 2.0)  # two requests of 1M tokens at $1/M
        self.assertTrue(value['break_even_reached'])
        code, out, err = self.usage()
        self.assertIn('List-price value versus your plan price', out)
        self.assertEqual(self.run_cli('plan', 'price', 'remove', '--harness', 'codex')[0], 0)
        self.assertNotIn('plan_value', json.loads(self.usage('--json')[1]))

    def test_credits_balance_is_a_dated_manual_note(self):
        self.assertEqual(self.run_cli('plan', 'credits', 'set', '--harness', 'codex', '250')[0], 0)
        code, out, err = self.usage('--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['credits']['codex']['balance'], 250)
        code, out, err = self.usage()
        self.assertIn('codex credits balance: 250 as you entered it', out)
        self.assertNotEqual(self.run_cli('plan', 'credits', 'set', '--harness', 'codex', '-1')[0], 0)
        self.assertEqual(self.run_cli('plan', 'credits', 'remove', '--harness', 'codex')[0], 0)
        self.assertNotIn('credits', json.loads(self.usage('--json')[1]))

    def test_hand_edited_bad_credits_date_is_dropped(self):
        self.assertEqual(self.run_cli('plan', 'credits', 'set', '--harness', 'codex', '5')[0], 0)
        path = self.db.with_name('usage-profile.json')
        path.write_text(json.dumps({'credits': {'codex': {'balance': 5, 'entered_at': '2026-12-01'}}}))
        path.chmod(0o600)
        code, out, err = self.usage()
        self.assertEqual(code, 0, err)
        self.assertNotIn('credits balance', out)

    def test_bad_price_rejected(self):
        for bad in ('0', '-5', 'nan', '1e9'):
            code, out, err = self.run_cli('plan', 'price', 'set', '--harness', 'claude', bad)
            self.assertNotEqual(code, 0, bad)

