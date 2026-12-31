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


def fake_coverage(files, covered_each=8, statements_each=10):
    per = {f: {'summary': {'covered_lines': covered_each, 'num_statements': statements_each}} for f in files}
    return {'files': per, 'totals': {'covered_lines': covered_each * len(files),
                                     'num_statements': statements_each * len(files)}}


VULTURE = '''tokenatlas/a.py:3: unused function 'f' (60% confidence)
tokenatlas/a.py:9: unused import 'os' (90% confidence)
test_x.py:4: unused variable 'y' (60% confidence)
'''


class BundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = produce.build(
            ROOT, NOW, 123, 1, SHA,
            coverage_report=fake_coverage(produce.package_files(ROOT)), tests_ok=True,
            vulture_text=VULTURE, versions={'coverage': '7.18.1', 'vulture': '2.16'})

    def test_five_metrics_with_registered_slot_refs(self):
        all_slots = json.loads((ROOT / 'docs/code-health/slots.json').read_text())['slots']
        core_slots = [s for s in all_slots if not s.get('custom')]
        custom_slots = [s for s in all_slots if s.get('custom')]
        metrics = self.docs['snapshots/objective.json']['metrics']
        custom = self.docs['snapshots/objective.json']['custom_metrics']
        self.assertEqual({s['metric'] for s in core_slots}, set(metrics))
        self.assertEqual({s['metric'] for s in custom_slots}, set(custom))
        for slot in core_slots:
            self.assertEqual(metrics[slot['metric']]['slot_ref'], slot['slot_ref'])
        for slot in custom_slots:
            m = custom[slot['metric']]
            self.assertEqual(m['slot_ref'], slot['slot_ref'])
            self.assertEqual(m['unit'], slot['unit'])
            self.assertEqual(m['status'], 'measured')
            self.assertEqual(m['source']['run_ref'], 'ref:github-run-123-attempt-1')
            for key in ('language', 'platform', 'scope_version'):
                self.assertEqual(m['source'][key], slot[key], slot['metric'])
        for name, metric in metrics.items():
            if metric['source'] is None:
                continue
            reg = next(s for s in core_slots if s['metric'] == name)
            for key in ('language', 'platform', 'scope_version'):
                self.assertEqual(metric['source'][key], reg[key], name)

    def test_custom_metrics_match_heimdall_contract(self):
        custom = self.docs['snapshots/objective.json']['custom_metrics']
        self.assertEqual(set(custom), {
            'silent_except_count', 'type_annotation_coverage',
            'module_boundary_debt', 'non_python_surface_health',
        })
        allowed_payload_keys = {'value', 'denominator', 'baseline', 'threshold', 'details'}
        for name, metric in custom.items():
            self.assertEqual(set(metric), {
                'observed_at', 'source', 'population', 'unit', 'status', 'payload', 'reason', 'slot_ref',
            }, name)
            payload = metric['payload']
            self.assertLessEqual(set(payload), allowed_payload_keys, name)
            self.assertIsInstance(payload['value'], (int, float), name)
            if 'details' in payload:
                self.assertLessEqual(len(payload['details']), 6, name)
                for k, v in payload['details'].items():
                    self.assertRegex(k, r'^[a-z][a-z0-9_]{0,39}$', (name, k))
                    self.assertIsInstance(v, (int, float, bool), (name, k))
        self.assertGreater(custom['type_annotation_coverage']['payload']['denominator'], 100)
        self.assertGreater(custom['non_python_surface_health']['payload']['details']['report_js_lines'], 500)
        self.assertGreater(custom['non_python_surface_health']['payload']['details']['worker_ts_lines'], 500)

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

    def test_unused_counts_only_package_findings_and_is_unqualified(self):
        unused = self.docs['snapshots/objective.json']['metrics']['unused_candidates']
        self.assertEqual(unused['status'], 'measured')
        payload = unused['payload']
        self.assertEqual((payload['candidate_count'], payload['uncertain_count']), (2, 2))
        self.assertEqual(payload['graph_status'], 'unqualified')
        self.assertNotIn('a.py', json.dumps(self.docs))
        self.assertNotIn("'os'", json.dumps(self.docs))

    def test_vulture_failure_or_garbage_is_not_measured(self):
        for text, code in (('', 1), ('usage: vulture ...', 2), ('something unexpected', 3)):
            docs = produce.build(ROOT, NOW, 1, 1, SHA, vulture_text=text, vulture_exit=code,
                                 versions={'vulture': '2.16'})
            self.assertEqual(docs['snapshots/objective.json']['metrics']['unused_candidates']['status'],
                             'failed', (text, code))
        clean = produce.build(ROOT, NOW, 1, 1, SHA, vulture_text='', vulture_exit=0, versions={'vulture': '2.16'})
        self.assertEqual(clean['snapshots/objective.json']['metrics']['unused_candidates']['payload']['candidate_count'], 0)

    def test_non_measured_slots_carry_no_payload_and_run_evidence_is_bound(self):
        snap = self.docs['snapshots/objective.json']['metrics']
        for name in ('ci_first_attempt', 'confirmed_regressions'):
            self.assertEqual((snap[name]['payload'], snap[name]['source'], snap[name]['population']),
                             (None, None, None))
        for ref, entry in self.docs['evidence-index.json']['refs'].items():
            if entry['kind'] == 'github-run':
                self.assertEqual((entry['run_id'], entry['attempt']), (123, 1), ref)

    def test_coverage_payload_rejects_inconsistent_reports(self):
        files = produce.package_files(ROOT)
        bad = fake_coverage(files); bad['totals']['covered_lines'] += 1
        with self.assertRaises(ValueError):
            produce.coverage_payload(bad, files)
        with self.assertRaises(ValueError):
            produce.coverage_payload(fake_coverage(files, 0, 0), files)

    def test_coverage_measured_and_failed_run_is_not_measured(self):
        cov = self.docs['snapshots/objective.json']['metrics']['coverage']
        self.assertEqual((cov['status'], cov['unit']), ('measured', 'lines'))
        self.assertEqual(cov['payload']['covered'] * 10, cov['payload']['eligible'] * 8)
        failed = produce.build(ROOT, NOW, 123, 1, SHA,
                               coverage_report=fake_coverage(produce.package_files(ROOT)), tests_ok=False)
        self.assertEqual(failed['snapshots/objective.json']['metrics']['coverage']['status'], 'failed')

    def test_coverage_inventory_mismatch_fails(self):
        docs = produce.build(ROOT, NOW, 123, 1, SHA, coverage_report=fake_coverage(['tokenatlas/x.py']),
                             tests_ok=True)
        self.assertEqual(docs['snapshots/objective.json']['metrics']['coverage']['status'], 'failed')

    def test_ci_and_regressions_unknown_when_omitted(self):
        metrics = self.docs['snapshots/objective.json']['metrics']
        self.assertEqual(metrics['ci_first_attempt']['status'], 'unknown')
        self.assertEqual(metrics['confirmed_regressions']['status'], 'unknown')

    def test_ci_first_attempt_measures_28d_push_attempt1_cohort(self):
        runs = {'workflow_runs': [
            # Included: push to master, attempt 1, completed, inside [NOW-28d, NOW)
            {'id': 1, 'event': 'push', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-26T10:00:00Z'},
            {'id': 2, 'event': 'push', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'failure', 'created_at': '2026-12-20T10:00:00Z'},
            {'id': 3, 'event': 'push', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'cancelled', 'created_at': '2026-12-15T10:00:00Z'},
            # Excluded: retry (attempt 2), pull_request, wrong branch, outside 28d window, in_progress
            {'id': 4, 'event': 'push', 'head_branch': 'master', 'run_attempt': 2,
             'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-26T11:00:00Z'},
            {'id': 5, 'event': 'pull_request', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-26T11:00:00Z'},
            {'id': 6, 'event': 'push', 'head_branch': 'other', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-26T11:00:00Z'},
            {'id': 7, 'event': 'push', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'completed', 'conclusion': 'success', 'created_at': '2026-11-01T10:00:00Z'},
            {'id': 8, 'event': 'push', 'head_branch': 'master', 'run_attempt': 1,
             'status': 'in_progress', 'conclusion': None, 'created_at': '2026-12-27T11:00:00Z'},
        ]}
        docs = produce.build(ROOT, NOW, 123, 1, SHA, ci_runs=runs)
        ci = docs['snapshots/objective.json']['metrics']['ci_first_attempt']
        self.assertEqual(ci['status'], 'measured')
        self.assertEqual(ci['source']['scope_version'], 'ci-first-attempt-master-v1')
        p = ci['payload']
        self.assertEqual((p['total_runs'], p['eligible_runs'], p['passed_runs'], p['failed_runs'], p['cancelled_runs']),
                         (3, 2, 1, 1, 1))
        self.assertEqual(p['pass_rate'], 0.5)
        bad = produce.build(ROOT, NOW, 123, 1, SHA, ci_runs={'workflow_runs': 'not-a-list'})
        self.assertEqual(bad['snapshots/objective.json']['metrics']['ci_first_attempt']['status'], 'failed')

    def test_confirmed_regressions_measures_repo_survey_and_flags_stale(self):
        survey = json.loads((ROOT / 'docs/code-health/regressions.json').read_text(encoding='utf-8'))
        fresh_now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        docs = produce.build(ROOT, fresh_now, 123, 1, SHA, regressions_survey=survey)
        reg = docs['snapshots/objective.json']['metrics']['confirmed_regressions']
        self.assertEqual(reg['status'], 'measured')
        self.assertEqual(reg['source']['scope_version'], 'reviewed-release-survey-v1')
        self.assertEqual(reg['payload']['confirmed_regressions'], 0)
        self.assertGreaterEqual(reg['payload']['releases_reviewed'], 4)
        # Stale review (> 14d old) becomes unknown honestly
        stale_now = datetime(2027, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
        stale = produce.build(ROOT, stale_now, 123, 1, SHA, regressions_survey=survey)
        self.assertEqual(stale['snapshots/objective.json']['metrics']['confirmed_regressions']['status'], 'unknown')
        self.assertEqual(stale['snapshots/objective.json']['metrics']['confirmed_regressions']['reason'], 'stale-review')
        # Malformed survey fails
        bad = produce.build(ROOT, fresh_now, 123, 1, SHA, regressions_survey={'reviewer_role': 'bot'})
        self.assertEqual(bad['snapshots/objective.json']['metrics']['confirmed_regressions']['status'], 'failed')

    def test_missing_inputs_leave_slots_unknown(self):
        docs = produce.build(ROOT, NOW, 123, 1, SHA)
        metrics = docs['snapshots/objective.json']['metrics']
        self.assertEqual(metrics['coverage']['status'], 'unknown')
        self.assertEqual(metrics['unused_candidates']['status'], 'unknown')

    def test_write_creates_closed_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            produce.write(tmp, self.docs)
            files = sorted(p.relative_to(tmp).as_posix() for p in Path(tmp).rglob('*') if p.is_file())
        self.assertEqual(files, ['evidence-index.json',
                                 'evidence/ci-first-attempt.json',
                                 'evidence/complexity.json',
                                 'evidence/confirmed-regressions.json',
                                 'evidence/coverage.json', 'evidence/custom-metrics.json',
                                 'evidence/unused-candidates.json', 'manifest.json',
                                 'snapshots/objective.json'])


if __name__ == '__main__':
    unittest.main()
