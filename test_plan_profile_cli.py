"""TOKEN-250: top, insights and usage apply the configured plan (usage-profile.json) like the HTML report."""
import json
import unittest
import unittest.mock

from test_fresh_report import payload
from test_plans_cli import PlansCli, row


def harness_row(identifier, stamp, turn, harness, **kw):
    r = row(identifier, stamp, turn, **kw)
    r['harness'] = harness
    r['origin'] = {'claude': 'cli'}.get(harness, harness)
    return r


class PlanProfileCli(PlansCli):
    def seed(self):
        self.insert([
            harness_row('c1', '2026-09-03T10:00:00+00:00', 'c-turn', 'claude', session='c'),
            harness_row('p1', '2026-09-03T11:00:00+00:00', 'p-turn', 'pi', session='p'),
            harness_row('x1', '2026-09-03T12:00:00+00:00', 'x-turn', 'codex', plan='pro', session='x'),
        ])

    def set_plan(self, harness, name):
        code, _out, err = self.run_cli('plan', 'set', '--harness', harness, name)
        self.assertEqual(code, 0, err)

    def turns(self):
        code, out, err = self.top('--json')
        self.assertEqual(code, 0, err)
        return {p['turn_id']: p for p in json.loads(out)['prompts']}

    def test_top_applies_manual_plan_and_marks_source(self):
        self.seed()
        before = self.turns()
        self.assertEqual((before['c-turn']['plan'], before['c-turn']['plan_source']), ('unknown', 'none'))
        self.set_plan('claude', 'max-5x')
        after = self.turns()
        self.assertEqual((after['c-turn']['plan'], after['c-turn']['plan_source']), ('max-5x', 'manual'))
        self.assertEqual((after['x-turn']['plan'], after['x-turn']['plan_source']), ('pro', 'observed'))
        code, out, err = self.top('--plan', 'max-5x', '--json')
        self.assertEqual([p['turn_id'] for p in json.loads(out)['prompts']], ['c-turn'])
        code, out, err = self.top()
        self.assertIn('Max 5×', out)

    def test_top_shows_dash_for_harnesses_without_plans(self):
        self.seed()
        code, out, err = self.top()
        self.assertEqual(code, 0, err)
        line = next(x for x in out.splitlines() if ' pi ' in x)
        self.assertNotIn('Unknown', line)
        self.assertIn('–', line)

    def test_insights_groups_configured_and_not_applicable(self):
        self.seed()
        self.set_plan('claude', 'max-5x')
        code, out, err = self.insights('--json')
        self.assertEqual(code, 0, err)
        plans = {p['plan']: p for p in json.loads(out)['subscriptions']['plans']}
        self.assertEqual(set(plans), {'max-5x', 'pro', 'n/a'})
        self.assertEqual(plans['n/a']['label'], 'n/a')
        self.assertNotIn('unknown', plans)

    def test_usage_json_meters_carry_configured_plan(self):
        from tokenatlas import quota_status
        self.seed()
        self.set_plan('claude', 'max-5x')
        meter = dict(harness='claude', account=None, plan_type=None, inferred_account=None, minutes=300, used_percent=10.0,
                     resets_at=None, observed_at=None)
        with unittest.mock.patch.object(quota_status, 'collect', return_value=[meter, dict(meter, harness='codex', plan_type='pro')]):
            code, out, err = self.run_cli('usage', '--prices', str(self.prices), '--json', '--days', '3650')
        self.assertEqual(code, 0, err)
        meters = {m['harness']: m for m in json.loads(out)['meters']}
        self.assertEqual((meters['claude']['plan_type'], meters['claude']['plan_source']), ('max-5x', 'manual'))
        self.assertEqual((meters['codex']['plan_type'], meters['codex']['plan_source']), ('pro', 'observed'))

    def test_cli_and_report_agree_on_plans(self):
        self.seed()
        self.set_plan('claude', 'max-5x')
        cli_plans = {p['harness']: (p['plan'], p['plan_source']) for p in self.turns().values()}
        html = self.state / 'r.html'
        code, _out, err = self.run_cli('report', '--html', str(html))
        self.assertEqual(code, 0, err)
        usage = payload(html.read_text(encoding='utf-8'))['usage']
        report_plans = {p['harness']: (p['plan'], p['source']) for p in usage['plans']}
        self.assertEqual(report_plans['claude'], ('max-5x', 'manual'))
        self.assertEqual(report_plans['codex'], ('pro', 'snapshot'))
        self.assertEqual(cli_plans['claude'], ('max-5x', 'manual'))
        self.assertEqual(cli_plans['codex'], ('pro', 'observed'))
        self.assertNotIn('pi', report_plans)


if __name__ == '__main__':
    unittest.main()
