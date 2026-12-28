import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tokenatlas import outcomes, sessions
from test_sessions import fake_price, rec, sub, ag, line

# fresh tokens x RATE: m-a 1e-6/token, m-b 2e-6/token
RECORDS = [rec('claude', 'S', 0), sub('S', 'a1', 1, fresh=1_000_000, out=0), sub('S', 'a2', 2, fresh=500_000, out=0),
           sub('S', 'a3', 3, model='m-b', fresh=500_000, out=0), sub('S', 'a4', 4, model='m-unk', fresh=1000, out=0),
           sub('S', 'a5', 5, fresh=1_000_000, out=0),
           rec('claude', 'T', 100, fresh=1_000_000, out=0), sub('T', 'b1', 101, fresh=1_000_000, out=0)]


def load(lines, tmp):
    p = Path(tmp) / 'outcomes.jsonl'
    p.write_text('\n'.join(lines) + '\n')
    p.chmod(0o600)
    return sessions.load_outcomes(p, None)


class OutcomesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)

    def run_(self, lines, records=RECORDS, **kw):
        return outcomes.summarize(records, fake_price, load(lines, self.tmp.name), **kw)

    def test_shares_cost_per_pass_and_coverage_across_sessions(self):
        r = self.run_([line('u1', [ag('a1')], 'pass'), line('u2', [ag('a2')], 'redo'), line('u3', [ag('a3')], 'wrong'),
                       line('u4', [ag('b1')], 'pass', root='T')])
        t = r['total']
        self.assertEqual(r['units'], 4)
        self.assertAlmostEqual(t['cost_usd'], 1 + 0.5 + 1 + 1)
        self.assertAlmostEqual(t['bad_cost_usd'], 1.5)
        self.assertAlmostEqual(t['bad_share'], 1.5 / 3.5)
        self.assertAlmostEqual(t['cost_per_pass_usd'], 1.0)
        self.assertAlmostEqual(r['total_cost_usd'], 5.5, places=2)
        self.assertAlmostEqual(r['coverage'], 3.5 / r['total_cost_usd'])
        self.assertEqual(set(r['by_model']), {'m-a', 'm-b'})
        self.assertEqual(r['by_harness']['claude']['units'], 4)

    def test_unpriced_unit_is_counted_but_out_of_shares(self):
        r = self.run_([line('u1', [ag('a1')], 'pass'), line('u2', [ag('a4')], 'redo')])
        self.assertEqual(r['units'], 2)
        self.assertEqual(r['unpriced_units'], 1)
        self.assertEqual(r['total']['by_outcome']['redo']['units'], 1)
        self.assertEqual(r['total']['bad_cost_usd'], 0)
        self.assertEqual(r['total']['bad_share'], 0.0)

    def test_overlapping_ratings_count_once_latest_wins(self):
        r = self.run_([line('first', [ag('a1')], 'pass', ts='2026-09-10T10:00:00Z'),
                       line('second', [ag('a1'), ag('a2')], 'redo', ts='2026-09-10T11:00:00Z')])
        self.assertEqual(r['units'], 1)  # the first unit lost its only thread
        self.assertAlmostEqual(r['total']['cost_usd'], 1.5)
        self.assertEqual(r['total']['by_outcome']['redo']['units'], 1)
        self.assertEqual(r['total']['by_outcome']['pass']['units'], 0)

    def test_unit_rated_twice_by_name_uses_latest(self):
        r = self.run_([line('u', [ag('a1')], 'wrong', ts='2026-09-10T10:00:00Z'), line('u', [ag('a1')], 'pass', ts='2026-09-10T12:00:00Z')])
        self.assertEqual(r['units'], 1)
        self.assertEqual(r['total']['by_outcome']['pass']['units'], 1)

    def test_malformed_line_is_reported_not_fatal_and_empty_file(self):
        r = self.run_([line('u1', [ag('a1')], 'pass'), 'not json'])
        self.assertEqual(r['malformed_lines'], 1)
        self.assertEqual(r['units'], 1)
        empty = outcomes.summarize(RECORDS, fake_price, sessions.Outcomes())
        self.assertEqual(empty['units'], 0)
        self.assertIsNone(empty['total']['bad_share'])
        self.assertFalse(empty['shown'])
        self.assertIn('No rated units', outcomes.render_text(empty))

    def test_window_limits_cost_and_coverage(self):
        end = datetime(2026, 9, 10, 10, 50, tzinfo=timezone.utc)  # excludes session T (minute 100)
        r = self.run_([line('u1', [ag('a1')], 'pass'), line('u4', [ag('b1')], 'pass', root='T')], end=end)
        self.assertEqual(r['units'], 1)
        self.assertEqual(r['units_outside_window'], 1)

    def test_shown_needs_units_and_coverage(self):
        r = self.run_([line('u1', [ag('a1')], 'pass')])
        self.assertFalse(r['shown'])
        many = [line(f'u{i}', [ag(f'a{i}')], 'pass') for i in (1, 2, 3, 5)]
        self.assertTrue(self.run_(many)['shown'])
        self.assertIn('covering', outcomes.render_text(r))

    def test_non_string_ts_is_not_fatal(self):
        r = self.run_([line('u1', [ag('a1')], 'pass', ts=123), line('u2', [ag('a2')], 'redo')])
        self.assertEqual(r['units'], 2)

    def test_same_root_written_two_ways_is_one_root(self):
        r = self.run_([line('u1', [ag('a1')], 'pass', root='S', ts='2026-09-10T10:00:00Z'),
                       line('u1', [ag('a1')], 'redo', root='claude:S', ts='2026-09-10T11:00:00Z')])
        self.assertEqual(r['units'], 1)
        self.assertEqual(r['total']['by_outcome']['redo']['units'], 1)
        self.assertAlmostEqual(r['total']['cost_usd'], 1.0)

    def test_thread_rated_under_two_roots_counts_once(self):
        recs = RECORDS + [rec('claude', 'a1x', 6, parent=None, fresh=1_000_000)]
        r = self.run_([line('u1', [ag('a1')], 'pass'), line('u2', [{'harness': 'claude', 'session': 'S'}], 'redo', root='S', ts='2026-09-10T12:00:00Z')], records=recs)
        self.assertLessEqual(r['rated_cost_usd'], r['total_cost_usd'] + 1e-9)
        self.assertLessEqual(r['coverage'], 1.0)


class OutcomesCliTests(unittest.TestCase):
    def test_outcomes_command_text_and_json(self):
        from test_sessions import CliTests
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from tokenatlas.__main__ import main
        case = CliTests()
        case.setUp()
        self.addCleanup(case.doCleanups)  # setUp ran outside unittest's runner: its patches must be undone here
        case.run_main('rate', 'S', '--unit', 'u1', '--thread', 'claude:agent:a1', '--outcome', 'redo')
        text = case.run_main('outcomes')
        self.assertIn('1 units rated, covering', text)
        self.assertIn('redo + wrong', text)
        data = json.loads(case.run_main('outcomes', '--json'))
        self.assertEqual(data['schema'], 'tokenatlas.outcomes/1')
        self.assertEqual(data['units'], 1)
        self.assertEqual(data['total']['by_outcome']['redo']['units'], 1)
        out = io.StringIO()
        with redirect_stdout(out), patch('sys.stderr', io.StringIO()):
            self.assertEqual(main(['--db', str(case.db), 'outcomes', '--days', '0']), 2)


if __name__ == '__main__':
    unittest.main()


class ReportOutcomes(unittest.TestCase):
    def test_section_present_unfiltered_absent_when_filtered_and_no_model_names_when_shared(self):
        from tokenatlas.report import build_report
        from test_insights import TABLE as T, ob
        rows = [ob('r1', '2026-12-20T10:00:00+00:00', model='gpt-a', harness='claude', provider='openai', session='S', fresh=1_000_000)]
        for r in rows:
            r.update(thread_kind='subagent', parent_session='S', agent='a1', sources=['/p/S/subagents/agent-a1.jsonl'])
        items = sessions.Outcomes([{'v': 1, 'root_session': 'S', 'unit': 'u', 'threads': [ag('a1')], 'outcome': 'pass', 'ts': '2026-12-20T11:00:00Z'}] * 3)
        now = datetime(2026, 12, 28, tzinfo=timezone.utc)
        rows.append(dict(rows[0], id='root', thread_kind='main', parent_session=None, agent='main', sources=[]))
        local = build_report(rows, {}, redact=False, table=T, now=now, outcome_items=items)
        shared = build_report(rows, {}, redact=True, table=T, now=now, outcome_items=items)
        filtered = build_report(rows, {}, redact=False, table=T, now=now, outcome_items=items, universe=rows)
        self.assertIsNotNone(local['outcomes'])
        self.assertIn('by_model', local['outcomes']['windows'][0])
        self.assertNotIn('by_model', shared['outcomes']['windows'][0])
        self.assertIsNone(filtered['outcomes'])


class TurnBadge(unittest.TestCase):
    def test_turn_outcomes_picks_the_worst_rating_among_the_threads_of_a_turn(self):
        recs = [rec('claude', 'S', 0), sub('S', 'a1', 1), sub('S', 'a2', 2)]
        items = sessions.Outcomes([{'v': 1, 'root_session': 'S', 'unit': 'x', 'threads': [ag('a1')], 'outcome': 'pass', 'ts': '2026-09-10T10:00:00Z'},
                                   {'v': 1, 'root_session': 'S', 'unit': 'y', 'threads': [ag('a2')], 'outcome': 'redo', 'ts': '2026-09-10T10:00:00Z'}])
        pairs = [(recs[0], 0), (recs[1], 0), (recs[2], 0), (recs[0], 1)]
        got = outcomes.turn_outcomes(recs, fake_price, items, pairs)
        self.assertEqual(got, {0: 'redo'})  # turn 1 holds only the unrated root request
        self.assertEqual(outcomes.turn_outcomes(recs, fake_price, sessions.Outcomes(), pairs), {})

    def test_same_agent_type_in_another_session_is_not_badged(self):
        def inline(session, minute):
            r = sub(session, 'Explore', minute)
            r['sources'] = []
            return r
        recs = [rec('claude', 'S1', 0), inline('S1', 1), rec('claude', 'S2', 10), inline('S2', 11)]
        items = sessions.Outcomes([{'v': 1, 'root_session': 'S1', 'unit': 'u', 'threads': [ag('Explore')], 'outcome': 'wrong', 'ts': '2026-09-10T10:00:00Z'}])
        got = outcomes.turn_outcomes(recs, fake_price, items, [(recs[1], 0), (recs[3], 1)])
        self.assertEqual(got, {0: 'wrong'})

    def test_report_marks_the_card_in_the_payload_and_the_page_shows_the_badge(self):
        from tokenatlas.report import build_report, render_report
        from test_insights import TABLE as T, ob
        main = ob('m1', '2026-12-20T10:00:00+00:00', model='gpt-a', harness='claude', provider='openai', session='S', turn='t1', fresh=1000)
        child = ob('c1', '2026-12-20T10:01:00+00:00', model='gpt-a', harness='claude', provider='openai', session='S', kind='subagent', fresh=1000)
        child.update(agent='a1', sources=['/p/S/subagents/agent-a1.jsonl'], turn_id=None)
        items = sessions.Outcomes([{'v': 1, 'root_session': 'S', 'unit': 'u', 'threads': [ag('a1')], 'outcome': 'wrong', 'ts': '2026-12-20T11:00:00Z'}])
        rep = build_report([main, child], {}, redact=True, table=T, now=datetime(2026, 12, 28, tzinfo=timezone.utc), outcome_items=items)
        self.assertEqual(list(rep['outcomes']['turns'].values()), ['wrong'])
        self.assertNotIn('S', json.dumps(rep['outcomes']['turns']))  # ordinals only
        self.assertIn('oc-badge', render_report(rep))
