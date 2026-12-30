import io
import json
import unittest
from contextlib import redirect_stdout

from tokenatlas import cli_contract, harnesses, insights, overhead, prompts, resume, history, sessions, limits, subscriptions


class RegistryTests(unittest.TestCase):
    def test_single_source_of_truth(self):
        self.assertEqual(harnesses.NAMES, ('claude', 'codex', 'pi', 'opencode', 'antigravity', 'gemini', 'mistral-vibe'))
        self.assertEqual(overhead.HARNESSES, harnesses.NAMES)
        self.assertEqual(sessions.HARNESSES, harnesses.NAMES)
        self.assertEqual(set(resume.COMMANDS), set(harnesses.NAMES))
        self.assertEqual(set(history.HARNESS_REVISION), set(harnesses.NAMES))
        self.assertEqual(insights.PUBLIC_HARNESS, frozenset(harnesses.NAMES))

    def test_unsupported_is_null_not_false(self):
        caps = harnesses.capabilities()
        self.assertIsNone(caps['antigravity']['interrupt_logged'])
        self.assertTrue(caps['claude']['interrupt_logged'])
        self.assertEqual(caps['claude']['credits'], 'not_applicable')
        self.assertEqual(caps['codex']['credits'], 'chatgpt_credits')
        self.assertEqual(caps['pi']['plan_source'], 'n/a')
        self.assertEqual(caps['opencode']['plan_source'], 'n/a')
        self.assertEqual(caps['claude']['cache_model'], 'explicit_ttl')
        self.assertEqual(caps['antigravity']['cache_model'], 'implicit')
        self.assertIsNone(caps['pi']['overhead_components'])
        for c in caps.values():
            self.assertNotIn(False, c.values())
            self.assertEqual(set(c), set(harnesses.CAPABILITY_KEYS))

    def test_json_outputs_carry_capabilities(self):
        for command in harnesses.CAPABILITY_COMMANDS:
            self.assertIn('capabilities', cli_contract.payload(command, {'x': 1}))
        self.assertNotIn('capabilities', cli_contract.payload('refresh', {'x': 1}))
        self.assertNotIn('capabilities', cli_contract.payload('usage', {'ok': False}))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli_contract.emit('top', {'prompts': []})
        out = json.loads(buf.getvalue())
        self.assertIsNone(out['capabilities']['antigravity']['interrupt_logged'])
        self.assertEqual(out['schema'], 'tokenatlas.top/1')


class BehaviourTests(unittest.TestCase):
    def test_interrupted_is_null_for_antigravity(self):
        from test_top_prompts import ob
        from test_pricing import TABLE
        for h, expected in (('claude', False), ('antigravity', None)):
            rows = [ob('a', '00', turn='t1', harness=h, fresh=5, out=5)]
            found = prompts.top_prompts(rows, TABLE, 5)['prompts']
            self.assertIs(found[0]['interrupted'], expected, h)
            self.assertIsNone(found[0]['stopped_request_at'])

    def test_a_flagged_stop_is_never_reported_for_a_harness_that_does_not_log_one(self):
        from test_top_prompts import ob
        from test_pricing import TABLE
        row = ob('a', '00', turn='t1', harness='antigravity', fresh=5, out=5)
        row['flags'] = ['interrupted']
        found = prompts.top_prompts([row], TABLE, 5)['prompts'][0]
        self.assertIsNone(found['interrupted'])
        self.assertIsNone(found['stopped_request_at'])

    def test_plan_source_is_none_when_no_row_carries_it_and_na_for_pi_and_opencode(self):
        from test_top_prompts import ob
        from test_pricing import TABLE
        found = prompts.top_prompts([ob('a', '00', turn='t1', fresh=5, out=5)], TABLE, 5)['prompts'][0]
        self.assertIsNone(found['plan_source'])
        for h in ('pi', 'opencode'):
            rows = subscriptions.apply_profile(subscriptions.annotate([ob('b', '01', turn='t2', harness=h, fresh=5)]), {'plans': {h: 'pro'}})
            self.assertEqual((rows[0]['plan'], rows[0]['plan_source']), ('unknown', 'n/a'))
        self.assertEqual(subscriptions.MANUAL_PLAN_HARNESSES, ('claude', 'antigravity'))
        self.assertEqual(subscriptions.NO_PLAN_HARNESSES, frozenset(('pi', 'opencode', 'gemini', 'mistral-vibe')))

    def test_overhead_not_supported_vs_none_found(self):
        import sqlite3
        con = sqlite3.connect(':memory:')
        overhead.ensure(con)
        base = dict(session='s', is_subagent=0, first_ts='2026-09-10T00:00:00Z', floor_tokens=10, floor_breakdown={'input': 10, 'cache_write': 0, 'cache_read': 0},
                    calls=1, components=[], skill_uses=[], tool_context=[], unidentified_skill_reads=0)
        overhead.save(con, 'pi', [dict(base, harness='pi')])
        overhead.save(con, 'claude', [dict(base, harness='claude')])
        got = overhead.summarize(con)['harnesses']
        self.assertIsNone(got['pi']['components_available'])
        self.assertFalse(got['pi']['components_supported'])
        self.assertIs(got['claude']['components_available'], False)
        self.assertTrue(got['claude']['components_supported'])
        text = overhead.render(overhead.summarize(con))
        self.assertIn('not supported for this harness', text)
        self.assertIn('none found in the scanned sessions', text)

    def test_interrupt_wording_states_antigravity(self):
        for lang in ('en', 'sv'):
            self.assertIn('Antigravity', json.load(open(__import__('pathlib').Path(insights.__file__).with_name('report_i18n.json'), encoding='utf-8'))[lang]['ins_interrupted_turns_c'])


if __name__ == '__main__':
    unittest.main()
