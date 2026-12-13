"""TOKEN-251: windows, timezones, empty ranges and meter notes are stated in every usage-style command."""
import json
import unittest
from datetime import datetime, timezone

from tokenatlas import harnesses, pricing, usage, window
import test_agent_cli as _base

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def rec(harness='claude', ts='2026-12-08T10:00:00+00:00', i=0):
    return dict(id=f'r{i}', harness=harness, provider='x', model='m', ts=ts, tokens=dict(fresh_input=10, cache_read=0, cache_write=0, output=1), complete=True)


class WindowHelpers(unittest.TestCase):
    def test_event_bounds_and_message(self):
        first, last = window.event_bounds([rec(ts='2026-09-29T10:00:00+00:00'), rec(ts='2026-03-01T00:00:00+00:00')])
        self.assertEqual((first, last), ('2026-03-01T00:00:00+00:00', '2026-09-29T10:00:00+00:00'))
        msg = window.empty_message(first, last, timezone.utc)
        self.assertIn('No data in this range. Last data: 2026-09-29; try --start 2026-09-22', msg)
        self.assertEqual(window.event_bounds([]), (None, None))


class UsageRender(unittest.TestCase):
    def view(self, records, rows=(), **kw):
        out = usage.build(records, pricing.load_prices(), rows, now=NOW, **kw)
        out['window'].update(timezone='UTC')
        return out

    def test_header_names_zone_and_default_range(self):
        out = self.view([rec()])
        out['window'].update(start='2026-12-01T12:00:00+00:00', end=NOW.isoformat(), default_range=True)
        head = usage.render_text(out, timezone.utc).splitlines()[0]
        self.assertEqual(head, 'Usage 2026-12-01 to 2026-12-08 (UTC, last 7 days by default)')

    def test_empty_window_points_at_last_data(self):
        out = self.view([])
        out['window'].update(first_event='2026-03-01T00:00:00+00:00', last_event='2026-09-29T10:00:00+00:00')
        text = usage.render_text(out, timezone.utc)
        self.assertIn('No data in this range. Last data: 2026-09-29; try --start 2026-09-22', text)

    def test_meter_notes_per_harness_without_a_meter(self):
        out = self.view([rec('antigravity', i=1), rec('pi', i=2), rec('opencode', i=3)])
        self.assertEqual([n['harness'] for n in out['meter_notes']], ['pi', 'opencode', 'antigravity'])
        text = usage.render_text(out, timezone.utc)
        for h in ('pi', 'opencode'):
            self.assertIn(f'  {h}: no vendor meter in local logs; 429 rejections count under limit hits', text)
        self.assertIn('  antigravity: no continuous vendor meter; a meter row appears after a logged 429 rejection', text)
        self.assertNotIn('no readings yet', text)

    def test_claude_without_reading_keeps_its_own_hint(self):
        out = self.view([rec('claude')])
        self.assertIn('claude: no readings yet (tokenatlas statusline records them)', usage.render_text(out, timezone.utc))

    def test_metered_harness_gets_no_note(self):
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=12.0, resets_at='2026-12-08T14:00:00+00:00', observed_at='2026-12-08T11:59:00+00:00')
        out = self.view([rec('claude')], [row])
        self.assertEqual(out['meter_notes'], [])

    def test_expired_meter_shows_last_seen_and_stale(self):
        row = dict(harness='claude', account=None, plan_type=None, minutes=300, used_percent=45.0, resets_at='2026-09-29T14:00:00+00:00', observed_at='2026-09-29T11:00:00+00:00')
        out = self.view([rec('claude')], [row])
        self.assertIn('(awaiting a new reading) · last seen 45% on 2026-09-29 (stale)', usage.render_text(out, timezone.utc))

    def test_every_harness_has_a_note_and_registry_agrees(self):
        for h in harnesses.NAMES:
            self.assertTrue(harnesses.meter_note(h))
        for h in harnesses.NAMES:
            note = harnesses.meter_note(h)
            if harnesses.HARNESSES[h].get('plan_meter'):  # a harness with a plan meter never claims there is none
                self.assertNotIn('no vendor meter', note)
                self.assertTrue('no readings yet' in note or 'a meter row appears' in note, h)
            else:
                self.assertIn('no vendor meter', note)


class Cli(unittest.TestCase):
    setUp = _base.AgentCli.setUp  # the same synthetic one-row history
    run_cli = _base.AgentCli.run_cli

    def test_usage_empty_range_hint_json_and_text(self):
        code, out, err = self.run_cli('usage', '--start', '2027-01-01', '--timezone', 'UTC')
        self.assertEqual(code, 4)
        self.assertIn('No data in this range. Last data: 2026-09-03; try --start 2026-08-27', err)
        code, out, err = self.run_cli('usage', '--start', '2027-01-01', '--timezone', 'UTC', '--json')
        self.assertEqual(code, 4)
        details = json.loads(err)['error']['details']
        self.assertEqual(details['last_event'], '2026-09-03T10:00:00+00:00')
        self.assertEqual(details['first_event'], details['last_event'])

    def test_empty_range_hint_follows_harness_filter(self):
        code, out, err = self.run_cli('usage', '--harness', 'pi', '--start', '2027-01-01', '--timezone', 'UTC')
        self.assertEqual(code, 4)
        self.assertIn('No data for this filter at all', err)
        self.assertNotIn('Last data', err)
        code, out, err = self.run_cli('usage', '--harness', 'pi', '--start', '2027-01-01', '--timezone', 'UTC', '--json')
        details = json.loads(err)['error']['details']
        self.assertEqual((details['first_event'], details['last_event']), (None, None))
        code, out, err = self.run_cli('top', '--harness', 'pi')
        self.assertEqual(code, 4)
        self.assertIn('No data for this filter at all', err)

    def test_usage_header_has_zone_and_window_json(self):
        code, out, err = self.run_cli('usage', '--start', '2026-09-01', '--end', '2026-10-01', '--timezone', 'UTC')
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[0], 'Usage 2026-09-01 to 2026-10-01 (UTC)')
        code, out, err = self.run_cli('usage', '--start', '2026-09-01', '--end', '2026-10-01', '--timezone', 'UTC', '--json')
        w = json.loads(out)['window']
        self.assertEqual((w['timezone'], w['default_range'], w['last_event']), ('UTC', False, '2026-09-03T10:00:00+00:00'))

    def test_usage_default_last_7_days_finds_nothing_in_old_history(self):
        code, out, err = self.run_cli('usage', '--timezone', 'UTC')
        self.assertEqual(code, 4)
        self.assertIn('No data in this range. Last data: 2026-09-03', err)

    def test_top_header_and_json_window(self):
        code, out, err = self.run_cli('top')
        self.assertEqual(code, 0, err)
        head = out.splitlines()[0]
        self.assertIn('all history (data 2026-09-03 to 2026-09-03)', head)
        self.assertIn('UTC; times below in Europe/Stockholm', head)
        w = json.loads(self.run_cli('top', '--json')[1])['window']
        self.assertEqual((w['range_timezone'], w['display_timezone'], w['start']), ('UTC', 'Europe/Stockholm', None))
        code, out, err = self.run_cli('top', '--start', '2027-01-01')
        self.assertEqual(code, 4)
        self.assertIn('No data in this range. Last data: 2026-09-03', err)

    def test_insights_header_is_truthful(self):
        code, out, err = self.run_cli('insights')
        self.assertEqual(code, 0, err)
        self.assertIn('Window: all history (data 2026-09-03 to 2026-09-03) · UTC', out)
        self.assertIn('end = latest collection or request, not the time of this command', out)
        w = json.loads(self.run_cli('insights', '--json')[1])['window']
        self.assertEqual((w['timezone'], w['last_event']), ('UTC', '2026-09-03T10:00:00+00:00'))


if __name__ == '__main__':
    unittest.main()
