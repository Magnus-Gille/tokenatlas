"""TOKEN-306: the Heimdall Code Health producer builds a closed v1 bundle."""
import ast
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('produce', ROOT / 'scripts/code_health/produce.py')
produce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(produce)

SHA = '0123456789abcdef0123456789abcdef01234567'
NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def complexity_of(src):
    return produce.function_complexity(ast.parse(src).body[0])


class ComplexityTests(unittest.TestCase):
    def test_counts_branches_and_boolops(self):
        self.assertEqual(complexity_of('def f():\n    return 1'), 1)
        self.assertEqual(complexity_of('def f(a, b):\n    if a and b:\n        return 1\n    return 2'), 3)

    def test_comprehension_filters_count(self):
        self.assertEqual(complexity_of('def f(xs):\n    return [x for x in xs if x if x > 1]'), 4)

    @unittest.skipUnless(sys.version_info >= (3, 10), 'match needs 3.10')
    def test_default_case_is_not_a_decision(self):
        src = 'def f(a):\n    match a:\n        case 1:\n            return 1\n        case _:\n            return 2'
        self.assertEqual(complexity_of(src), 2)

    def test_tests_are_excluded_and_missing_source_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'tokenatlas' / 'tests').mkdir(parents=True)
            (root / 'tokenatlas' / 'a.py').write_text('def f():\n    return 1\n')
            (root / 'tokenatlas' / 'tests' / 'b.py').write_text('def g():\n    return 1\n')
            (root / 'tokenatlas' / 'test_c.py').write_text('def h():\n    return 1\n')
            self.assertEqual(produce.scan_functions(root)[0], 1)
            with self.assertRaises(SystemExit):
                produce.scan_functions(root, 'missing')

    def test_nested_function_not_counted_in_parent(self):
        src = 'def f(a):\n    def g(b):\n        if b:\n            return 1\n    return g'
        self.assertEqual(complexity_of(src), 1)


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.docs = produce.build(ROOT, NOW, 123, 1, SHA)

    def test_five_metrics_with_registered_slot_refs(self):
        slots = json.loads((ROOT / 'docs/code-health/slots.json').read_text())['slots']
        metrics = self.docs['snapshots/objective.json']['metrics']
        self.assertEqual({s['metric'] for s in slots}, set(metrics))
        for slot in slots:
            self.assertEqual(metrics[slot['metric']]['slot_ref'], slot['slot_ref'])
        source = metrics['complex_functions']['source']
        reg = next(s for s in slots if s['metric'] == 'complex_functions')
        for key in ('language', 'platform', 'scope_version'):
            self.assertEqual(source[key], reg[key])

    def test_every_ref_resolves_in_evidence_index(self):
        refs = self.docs['evidence-index.json']['refs']
        snap = self.docs['snapshots/objective.json']
        found = set(re.findall(r'"(ref:[a-z0-9][a-z0-9-]{0,95})"', json.dumps(snap)))
        found.discard(snap['snapshot_id'])
        self.assertLessEqual(found, set(refs))

    def test_measured_counts_are_consistent(self):
        payload = self.docs['snapshots/objective.json']['metrics']['complex_functions']['payload']
        self.assertGreater(payload['eligible_functions'], 100)
        self.assertLessEqual(payload['above_threshold_functions'], payload['eligible_functions'])

    def test_write_creates_closed_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            produce.write(tmp, self.docs)
            files = sorted(p.relative_to(tmp).as_posix() for p in Path(tmp).rglob('*') if p.is_file())
        self.assertEqual(files, ['evidence-index.json', 'evidence/complexity.json',
                                 'evidence/not-collected.json', 'manifest.json',
                                 'snapshots/objective.json'])


if __name__ == '__main__':
    unittest.main()
