"""Next actions (TOKEN-106): each rule on a synthetic dataset, evidence linkage, determinism, ranking, privacy and the CLI."""
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tokenatlas import actions, insights
from tokenatlas.insights import cost_facts
from test_insights import TABLE, ob, M


def big_rows(n=3, tokens=6 * M):
    # output price 10 per million for m1: 6M tokens = $60 per turn (above the $50 big-turn threshold)
    rows = [ob(f'b{i}', f'2026-09-03T10:{i:02d}:00+00:00', model='m1', harness='claude', provider='openai', session='s', turn=f't{i}', out=tokens) for i in range(n)]
    return rows + [ob('small', '2026-09-03T11:00:00+00:00', model='m1', harness='claude', provider='openai', session='s', turn='tz', out=M // 10)]


def fast_rows(n=12):
    return [ob(f'f{i}', f'2026-09-03T10:{i:02d}:00+00:00', model='gpt-t', fresh=M, tariff={'service_tier': 'fast'}, session=f's{i}') for i in range(n)]


def ladder_rows():
    return [ob(f'a{i}', f'2026-09-03T10:{i:02d}:00+00:00', model='gpt-a', fresh=3 * M, session=f's{i}') for i in range(2)]  # 2 x $6


def ids(built):
    return [a['id'] for a in built['actions']]


class RuleTests(unittest.TestCase):
    def test_big_turns_rule_and_evidence_trace_to_the_fact(self):
        res = cost_facts(big_rows(), TABLE)
        built = actions.build(res)
        a = next(x for x in built['actions'] if x['id'] == 'split_big_turns')
        fact = next(f for f in res['facts'] if f['id'] == 'big_turns')
        self.assertEqual(a['fact_ids'], ['big_turns'])
        for e in a['evidence']:  # every shown number is a fact value
            self.assertEqual(e['value'], fact['values'][e['key']])
        self.assertAlmostEqual(a['params']['cost_usd'], fact['values']['cost'])
        self.assertEqual(a['evidence_cost_usd'], fact['values']['cost'])

    def test_big_turns_below_thresholds_is_omitted(self):
        self.assertNotIn('split_big_turns', ids(actions.build(cost_facts(big_rows(n=2), TABLE))))  # fewer than MIN_BIG_TURNS
        many_small = big_rows(n=3) + [ob(f'x{i}', f'2026-09-03T12:{i:02d}:00+00:00', model='m1', harness='claude', provider='openai', session='s', turn=f'x{i}', out=5 * M)
                                      for i in range(10)]  # 10 x $50 more big turns keep share high; use a tiny threshold below instead
        res = cost_facts(many_small, TABLE, big_turn=200.0)  # no turn that big: no fact at all
        self.assertNotIn('split_big_turns', ids(actions.build(res)))

    def test_fast_tier_rule(self):
        built = actions.build(cost_facts(fast_rows(), TABLE))
        a = next(x for x in built['actions'] if x['id'] == 'compare_fast_tier')
        self.assertEqual(a['params']['requests'], 12)
        self.assertAlmostEqual(a['params']['extra_usd'], 24.0)
        self.assertEqual(a['fact_ids'], ['premium_tiers'])
        self.assertNotIn('compare_fast_tier', ids(actions.build(cost_facts(fast_rows(n=5), TABLE))))  # under MIN_TIER_REQUESTS

    def test_model_ladder_rule_asks_for_an_experiment_not_a_verdict(self):
        built = actions.build(cost_facts(ladder_rows(), TABLE))
        a = next(x for x in built['actions'] if x['id'] == 'compare_models')
        self.assertEqual(a['params']['model'], 'gpt-a')
        self.assertLessEqual(a['params']['alt_usd'], actions.LADDER_RATIO * a['params']['model_usd'])
        text = actions.render(a, 'prompt') + actions.render(a, 'why')
        self.assertIn('does not', text.lower())
        for word in ('save', 'saving', 'waste', 'better model'):
            self.assertNotIn(word, text.lower())

    def test_empty_unpriced_and_thin_data_are_honest(self):
        empty = actions.build(cost_facts([], TABLE))
        self.assertEqual((empty['actions'], empty['reason']), ([], 'no_priced_requests'))
        unpriced = actions.build(cost_facts([ob('u', model='mystery', fresh=M)], TABLE))
        self.assertEqual((unpriced['actions'], unpriced['reason']), ([], 'no_priced_requests'))
        thin = actions.build(cost_facts([ob('t', model='gpt-c', fresh=1000)], TABLE))
        self.assertEqual((thin['actions'], thin['reason']), ([], 'no_rule_matched'))
        self.assertIn('No action applies', actions.render_text(empty))

    def test_incomplete_counters_are_flagged_as_lower_bound(self):
        rows = big_rows()
        rows[0]['complete'] = False
        a = next(x for x in actions.build(cost_facts(rows, TABLE))['actions'] if x['id'] == 'split_big_turns')
        self.assertTrue(a['lower_bound'])


class RankingAndDeterminism(unittest.TestCase):
    def rows(self):
        return big_rows() + fast_rows() + [dict(r, id='L' + r['id']) for r in ladder_rows()]

    def test_same_observations_give_the_same_actions(self):
        a = actions.with_text(actions.build(cost_facts(self.rows(), TABLE)))
        b = actions.with_text(actions.build(cost_facts(list(reversed(self.rows())), TABLE)))
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))

    def test_ranked_by_evidence_cost_one_action_per_rule(self):
        built = actions.build(cost_facts(self.rows(), TABLE))
        self.assertEqual(len(ids(built)), len(set(ids(built))))
        costs = [a['evidence_cost_usd'] for a in built['actions']]
        self.assertEqual(costs, sorted(costs, reverse=True))
        self.assertEqual([a['rank'] for a in built['actions']], list(range(1, len(costs) + 1)))

    def test_only_the_costliest_model_gap_is_offered(self):
        rows = ladder_rows() + [ob(f'e{i}', f'2026-09-03T11:{i:02d}:00+00:00', model='gpt-e', fresh=3 * M, session=f'e{i}') for i in range(2)]
        built = actions.build(cost_facts(rows, TABLE))
        self.assertEqual(ids(built).count('compare_models'), 1)


class Privacy(unittest.TestCase):
    def test_texts_hold_only_numbers_public_model_names_and_placeholders(self):
        rows = [dict(r, project_id='/w/secretapp', project_label='secretapp', cwd='/home/magnus/secretapp') for r in big_rows() + fast_rows() + ladder_rows()]
        built = actions.with_text(actions.build(cost_facts(rows, TABLE)))
        blob = json.dumps(built)
        for secret in ('secretapp', '/w/', '/home/'):
            self.assertNotIn(secret, blob)
        for a in built['actions']:
            self.assertRegex(a['text']['prompt'], r'\[[A-Z ,a-z]*[A-Z]{2,}[^\]]*\]')  # placeholders for the user to fill in
            self.assertNotRegex(a['text']['prompt'], r'\{\w+\}')  # no unfilled parameter


class Cli(unittest.TestCase):
    def test_actions_command_text_and_json(self):
        from test_sessions import CliTests
        case = CliTests()
        case.setUp()
        self.addCleanup(case.doCleanups)  # setUp ran outside unittest's runner: its patches must be undone here
        text = case.run_main('actions')
        self.assertIn('Next actions', text)
        data = json.loads(case.run_main('actions', '--json'))
        self.assertEqual(data['schema'], 'tokenatlas.actions/1')
        self.assertEqual(data['actions'], [])  # the tiny fixture history matches no rule


if __name__ == '__main__':
    unittest.main()


class ReportPayload(unittest.TestCase):
    NOW = None

    def build(self, redact):
        from datetime import datetime, timezone
        from tokenatlas.report import build_report
        rows = [dict(r, ts=r['ts'].replace('2026-09-03', '2026-12-20'), project_label='secretapp') for r in big_rows() + fast_rows()]
        return build_report(rows, {}, redact=redact, table=TABLE, now=datetime(2026, 12, 28, 12, tzinfo=timezone.utc))

    def test_each_window_carries_actions_with_keys_not_texts(self):
        for redact in (False, True):
            rep = self.build(redact)
            for w in rep['insights']['windows']:
                self.assertEqual({a['id'] for a in w['actions']['actions']}, {'split_big_turns', 'compare_fast_tier'})
                for a in w['actions']['actions']:
                    self.assertNotIn('text', a)
            self.assertNotIn('secretapp', json.dumps(rep['insights']))

    def test_every_action_text_key_exists_in_both_languages(self):
        i18n = json.loads((Path(actions.__file__).parent / 'report_i18n.json').read_text(encoding='utf-8'))
        for rule in actions.RULES:
            for field in ('title', 'why', 'experiment', 'prompt'):
                for lang in ('en', 'sv'):
                    self.assertIn(f'nx_{rule}_{field}', i18n[lang], (rule, field, lang))
        for lang in ('en', 'sv'):  # the page's own copy
            for key in ('nx_e', 'nx_title', 'nx_p', 'nx_window', 'nx_copy', 'nx_copied', 'nx_note', 'nx_w_30d', 'nx_w_all', 'nx_empty_no_rule_matched', 'nx_empty_no_priced_requests', 'nx_teaser_label', 'nx_teaser_all'):
                self.assertIn(key, i18n[lang], (key, lang))

    def test_answer_card_carries_the_next_step_teaser(self):
        page = (Path(actions.__file__).parent / 'report_template.html').read_text(encoding='utf-8')
        self.assertLess(page.index('id="answer-next"'), page.index('id="answer-tools"'))  # inside the answer card, above the tables
        self.assertIn("renderNextTeaser(A)", page)
