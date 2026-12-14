"""TOKEN-251: the unit and cost-shape convention; old and new keys agree."""
import io
import json
import unittest
from contextlib import redirect_stdout

from tokenatlas import cli_contract, labels, overhead, units


def labels_lookup(path):
    return labels.lookup('insights', path)


class UnitsTests(unittest.TestCase):
    def test_float_cost_gets_cost_usd(self):
        out = units.add_aliases({'prompts': [{'cost': 1.5}, {'cost': None}], 'totals': {'cost': 0.0}})
        self.assertEqual([p['cost_usd'] for p in out['prompts']], [1.5, None])
        self.assertEqual(out['totals']['cost_usd'], 0.0)

    def test_currency_map_cost_gets_usd_float(self):
        out = units.add_aliases({'cost': {'USD': 2.0, 'EUR': 1.0}, 'x': {'cost': {}}, 'y': {'cost': {'EUR': 1.0}}})
        self.assertEqual(out['cost'], {'USD': 2.0, 'EUR': 1.0})
        self.assertEqual(out['cost_usd'], 2.0)
        self.assertIsNone(out['x']['cost_usd'])
        self.assertNotIn('cost_usd', out['y'])  # no USD amount: never a guess

    def test_non_usd_float_and_existing_key_are_left_alone(self):
        self.assertNotIn('cost_usd', units.add_aliases({'cost': 3.0, 'currency': 'EUR'}))
        self.assertEqual(units.add_aliases({'cost': 3.0, 'cost_usd': 9.0})['cost_usd'], 9.0)

    def test_penalty_cost_usd_is_not_the_cost(self):
        self.assertNotIn('cost_usd', units.add_aliases({'penalty_cost_usd': 4.0}))
        self.assertEqual(units.add_aliases({'cost': 1.0, 'penalty_cost_usd': 4.0})['cost_usd'], 1.0)

    def test_null_usd_in_map_is_null_cost_usd(self):
        self.assertIsNone(units.add_aliases({'cost': {'USD': None}})['cost_usd'])

    def test_excluded_cost_reason_counts_are_not_money(self):
        out = units.add_aliases({'excluded': {'cost': {'USD': 3, 'other': 1}, 'requests': 2}})
        self.assertNotIn('cost_usd', out['excluded'])
        self.assertEqual(out['excluded']['cost'], {'USD': 3, 'other': 1})

    def test_mwh_has_wh_twin(self):
        out = units.add_aliases({'mid_mwh': 2500, 'parts': [{'mwh': 10, 'share': 0.1}], 'low_mwh': None})
        self.assertEqual(out['mid_wh'], 2.5)
        self.assertEqual(out['parts'][0]['wh'], 0.01)
        self.assertIn('low_wh', out)
        self.assertIsNone(out['low_wh'])

    def test_age_seconds_twins(self):
        self.assertEqual(units.add_aliases({'last_snapshot_age': 90})['last_snapshot_age_s'], 90)
        self.assertIsNone(units.add_aliases({'last_snapshot_age': None})['last_snapshot_age_s'])
        self.assertEqual(units.add_aliases({'age_seconds': 5})['age_s'], 5)

    def test_old_keys_are_unchanged(self):
        data = {'a': [{'cost': {'USD': 1.0}, 'mid_mwh': 3, 'last_snapshot_age': 7}], 'cost': 2.0}
        out = units.add_aliases(data)
        for k, v in data.items():
            if k == 'a':
                for key, value in v[0].items():
                    self.assertEqual(out['a'][0][key], value)
            else:
                self.assertEqual(out[k], v)

    def test_emit_adds_aliases_and_labels(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli_contract.emit('top', {'total_prompts': 1, 'prompts': [{'cost': 1.25, 'cost_complete': True, 'tokens': {}}]})
        row = json.loads(buf.getvalue())['prompts'][0]
        self.assertEqual(row['cost'], row['cost_usd'])

    def test_emit_energy_fact_wh_agrees_and_is_labelled_estimate(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli_contract.emit('insights', {'requests': 1, 'facts': [{'id': 'energy', 'provenance': 'estimate', 'values': {'mid_mwh': 2120.0, 'parts': [{'part': 'output', 'mwh': 1400, 'share': 0.66}]}}]})
        out = json.loads(buf.getvalue())
        v = out['facts'][0]['values']
        self.assertAlmostEqual(v['mid_wh'] * 1000, v['mid_mwh'])
        self.assertAlmostEqual(v['parts'][0]['wh'] * 1000, v['parts'][0]['mwh'])
        self.assertEqual(labels_lookup('facts[].values.mid_wh'), 'estimate')

    def test_overhead_share_is_pct_over_100_over_100(self):
        self.assertEqual(overhead._cost_shares([({'USD': 1.0}, {'USD': 4.0})]), {'USD': 25.0})
        self.assertEqual(overhead._cost_shares([({'USD': 1.0}, {'USD': 4.0})], 1), {'USD': 0.25})
        self.assertAlmostEqual(overhead._share(1, 4, 1), 0.25)


if __name__ == '__main__':
    unittest.main()
