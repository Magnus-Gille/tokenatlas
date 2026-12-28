#!/usr/bin/env python3
"""Build the Heimdall Code Health artifact directory (contract v1) for tokenatlas.

Measured: ``complex_functions`` (stdlib ``ast``, cyclomatic complexity per
``def``/``async def`` in the ``tokenatlas`` package), ``coverage`` (coverage.py
line coverage from a JSON report, only when the whole test run passed) and
``unused_candidates`` (vulture findings, always an unqualified graph).
``ci_first_attempt`` is ``unsupported`` (the v1 contract fixes branch ``main``;
tokenatlas uses ``master``) and ``confirmed_regressions`` stays ``unknown``
until a maintainer has reviewed a release cohort.

The output directory holds manifest.json, evidence-index.json,
snapshots/objective.json and the evidence/*.json files. It contains only counts
and hashes: no paths of user data, no content from sessions.
"""
import argparse
import ast
import hashlib
import json
from importlib import metadata as importlib_metadata
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = 'tokenatlas'
THRESHOLD = 15
ALGORITHM = 'cyclomatic-complexity-v1'
METRIC_VERSION = 'objective-metrics-v1'
SCOPE_VERSION = 'py-package-functions-v1'
COVERAGE_SCOPE_VERSION = 'py-package-lines-v1'
UNUSED_SCOPE_VERSION = 'py-vulture-unqualified-v1'
LANGUAGE = 'python'
PLATFORM = 'linux-x64'
OWNER, NAME = 'Magnus-Gille', 'tokenatlas'
CONTRACT_VERSION = '1.0'


_BRANCHING = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp,
              ast.ExceptHandler)
_MATCH_CASE = getattr(ast, 'match_case', None)


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _digest(obj):
    return _sha256_bytes(json.dumps(obj, sort_keys=True, separators=(',', ':')).encode())


def _is_default_case(case):
    """An unconditional ``case _:`` is not a decision."""
    pattern = case.pattern
    return (case.guard is None and type(pattern).__name__ == 'MatchAs'
            and pattern.pattern is None)


def _is_test_path(path):
    return 'tests' in path.parts or path.name.startswith('test_') or path.name == 'conftest.py'


def function_complexity(func):
    """Cyclomatic complexity of one function, nested functions counted separately."""
    total = 1
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, _BRANCHING):
            total += 1
        elif isinstance(node, ast.comprehension):
            total += 1 + len(node.ifs)
        elif _MATCH_CASE is not None and isinstance(node, _MATCH_CASE):
            if not _is_default_case(node):
                total += 1
        elif isinstance(node, ast.BoolOp):
            total += len(node.values) - 1
        stack.extend(ast.iter_child_nodes(node))
    return total


def scan_functions(root, source_dir=SOURCE_DIR):
    """Return (eligible, above_threshold, parsed_files) for the package source."""
    eligible = above = files = 0
    for path in sorted((root / source_dir).rglob('*.py')):
        if _is_test_path(path.relative_to(root / source_dir)):
            continue
        tree = ast.parse(path.read_bytes(), filename=str(path))
        files += 1
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                eligible += 1
                if function_complexity(node) > THRESHOLD:
                    above += 1
    if files == 0 or eligible == 0:
        raise SystemExit(f'code-health: no Python source found under {source_dir}/')
    return eligible, above, files


def _git_sha(root):
    sha = os.environ.get('GITHUB_SHA')
    if sha:
        return sha
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


def _tool_version():
    return 'ast-{}.{}'.format(*sys.version_info[:2])


def _slot(slot_ref, status, unit, reason, observed_at):
    return {'slot_ref': slot_ref, 'status': status, 'reason': reason,
            'observed_at': observed_at, 'unit': unit, 'source': None,
            'population': None, 'payload': None}


def _source(run_ref, attempt, tool, version, scope_version, metric_version, config, scope):
    return {
        'run_ref': run_ref, 'attempt': attempt,
        'tool': {'name': tool, 'version': version},
        'language': LANGUAGE, 'platform': PLATFORM, 'feature_refs': [],
        'metric_version': metric_version, 'scope_version': scope_version,
        'config_digest': {'algorithm': 'sha256', 'value': config},
        'scope_digest': {'algorithm': 'sha256', 'value': scope},
    }


def package_files(root, source_dir=SOURCE_DIR):
    """Repo-relative POSIX paths of the non-test package sources (the declared inventory)."""
    base = root / source_dir
    return sorted(p.relative_to(root).as_posix() for p in base.rglob('*.py')
                  if not _is_test_path(p.relative_to(base)))


def coverage_payload(report, expected_files):
    """Turn a ``coverage json`` report into the contract payload; raise ValueError if unusable."""
    files = {k.replace(chr(92), '/'): v for k, v in report.get('files', {}).items()}
    if sorted(files) != sorted(expected_files):
        raise ValueError('coverage source inventory differs from the declared package files')
    covered = sum(f['summary']['covered_lines'] for f in files.values())
    eligible = sum(f['summary']['num_statements'] for f in files.values())
    total = report.get('totals', {})
    if total.get('covered_lines') != covered or total.get('num_statements') != eligible:
        raise ValueError('coverage totals do not equal the per-file inventory')
    if eligible < 1 or covered > eligible:
        raise ValueError('coverage denominator or numerator is invalid')
    emitted = sum(1 for f in files.values() if f['summary']['num_statements'] > 0)
    return {
        'profile_refs': ['ref:coverage-profile-clean'], 'measure': 'lines',
        'covered': covered, 'eligible': eligible,
        'emitted_source_files': emitted, 'eligible_source_files': len(expected_files),
        'includes_inline_tests': False, 'clean_profiles': True,
        'source_inventory': 'complete-declared-inventory',
    }


def _unparsed_vulture_lines(text):
    pattern = re.compile(r'^.+:\d+: .*\(\d+% confidence\)$')
    return [line for line in text.splitlines() if line.strip() and not pattern.match(line.strip())]


def vulture_counts(text, source_dir=SOURCE_DIR):
    """Count vulture findings inside the package, by kind (no names or paths)."""
    counts = {}
    for line in text.splitlines():
        m = re.match(r'^(.+?):\d+: (unused [a-z ]+?) \S.*\((\d+)% confidence\)$', line.strip())
        if not m:
            continue
        path = m.group(1).replace(chr(92), '/')
        if not path.startswith(source_dir + '/'):
            continue
        counts[m.group(2)] = counts.get(m.group(2), 0) + 1
    return counts


def _installed_version(name):
    try:
        return importlib_metadata.version(name)
    except importlib_metadata.PackageNotFoundError:
        return None


def build(root, now, run_id, attempt, commit, coverage_report=None, tests_ok=False,
          vulture_text=None, vulture_exit=0, versions=None):
    versions = {'coverage': _installed_version('coverage'), 'vulture': _installed_version('vulture'),
                **{k: v for k, v in (versions or {}).items() if v}}
    eligible, above, files = scan_functions(root)
    ts = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    stamp = now.strftime('%Y%m%d')
    base = f'ref:collection-gha-{run_id}-attempt-{attempt}'
    producer_sha = _sha256_bytes(Path(__file__).read_bytes())
    run_refs = {'complexity': f'{base}-complexity'}
    complexity = {
        'slot_ref': 'ref:slot-complex-functions', 'status': 'measured',
        'observed_at': ts, 'unit': 'functions',
        'source': _source(
            run_refs['complexity'], attempt, 'python-ast-complexity', _tool_version(),
            SCOPE_VERSION, METRIC_VERSION,
            _digest({'producer_sha256': producer_sha, 'threshold': THRESHOLD, 'algorithm': ALGORITHM}),
            _digest({'scope_version': SCOPE_VERSION, 'source_dir': SOURCE_DIR,
                     'kinds': ['FunctionDef', 'AsyncFunctionDef'], 'excluded': ['tests', 'lambdas']})),
        'population': {
            'included_refs': ['ref:inventory-python-functions'],
            'excluded_refs': ['ref:scope-tests-and-lambdas'],
        },
        'payload': {
            'algorithm': ALGORITHM, 'threshold': THRESHOLD,
            'eligible_functions': eligible, 'above_threshold_functions': above,
        },
        'reason': None,
    }
    metrics = {'complex_functions': complexity}
    evidence_files = {}
    refs = {
        'ref:slot-complex-functions': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
        'ref:inventory-python-functions': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
        'ref:scope-tests-and-lambdas': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
    }
    evidence_files['evidence/complexity.json'] = {
        'algorithm': ALGORITHM, 'threshold': THRESHOLD, 'files': files,
        'eligible_functions': eligible, 'above_threshold_functions': above,
        'included': 'def and async def in the tokenatlas package',
        'excluded': 'tests, conftest, lambdas'}

    # coverage.py
    cov = _slot('ref:slot-coverage', 'unknown', 'lines', 'not-collected', ts)
    refs['ref:slot-coverage'] = {'kind': 'artifact-file', 'path': 'evidence/coverage.json'}
    cov_evidence = {'status': 'not-collected'}
    if coverage_report is not None:
        if not tests_ok:
            cov = _slot('ref:slot-coverage', 'failed', 'lines', 'incomplete-input', ts)
            cov_evidence = {'status': 'failed', 'cause': 'the test run did not pass'}
        elif not versions['coverage']:
            cov = _slot('ref:slot-coverage', 'failed', 'lines', 'incomplete-input', ts)
            cov_evidence = {'status': 'failed', 'cause': 'coverage.py version unknown'}
        else:
            try:
                payload = coverage_payload(coverage_report, package_files(root))
            except (ValueError, KeyError, TypeError) as err:
                cov = _slot('ref:slot-coverage', 'failed', 'lines', 'incomplete-input', ts)
                cov_evidence = {'status': 'failed', 'cause': str(err)}
            else:
                run_refs['coverage'] = f'{base}-coverage'
                cov = {
                    'slot_ref': 'ref:slot-coverage', 'status': 'measured', 'observed_at': ts,
                    'unit': 'lines', 'reason': None, 'payload': payload,
                    'source': _source(
                        run_refs['coverage'], attempt, 'coverage-py', versions.get('coverage', 'unknown'),
                        COVERAGE_SCOPE_VERSION, 'coverage-lines-v1',
                        _digest({'producer_sha256': producer_sha, 'measure': 'lines',
                                 'runner': 'unittest discover', 'coverage': versions.get('coverage')}),
                        _digest({'scope_version': COVERAGE_SCOPE_VERSION, 'source_dir': SOURCE_DIR,
                                 'inventory': 'every non-test .py in the package; subprocesses not measured'})),
                    'population': {'included_refs': ['ref:inventory-coverage-python'],
                                   'excluded_refs': ['ref:scope-tests-and-excluded-tests']},
                }
                refs['ref:coverage-profile-clean'] = {'kind': 'artifact-file', 'path': 'evidence/coverage.json'}
                refs['ref:inventory-coverage-python'] = {'kind': 'artifact-file', 'path': 'evidence/coverage.json'}
                refs['ref:scope-tests-and-excluded-tests'] = {'kind': 'artifact-file', 'path': 'evidence/coverage.json'}
                cov_evidence = {'status': 'measured', 'covered': payload['covered'],
                                'eligible': payload['eligible'], 'files': payload['emitted_source_files']}
    metrics['coverage'] = cov
    evidence_files['evidence/coverage.json'] = cov_evidence

    # vulture
    unused = _slot('ref:slot-unused-candidates', 'unknown', 'candidates', 'not-collected', ts)
    refs['ref:slot-unused-candidates'] = {'kind': 'artifact-file', 'path': 'evidence/unused-candidates.json'}
    unused_evidence = {'status': 'not-collected'}
    if vulture_text is not None and (vulture_exit not in (0, 3) or not versions['vulture']):
        unused = _slot('ref:slot-unused-candidates', 'failed', 'candidates', 'producer-error', ts)
        unused_evidence = {'status': 'failed', 'cause': 'vulture did not run cleanly'}
    elif vulture_text is not None and _unparsed_vulture_lines(vulture_text):
        unused = _slot('ref:slot-unused-candidates', 'failed', 'candidates', 'incomplete-input', ts)
        unused_evidence = {'status': 'failed', 'cause': 'vulture output could not be parsed'}
    elif vulture_text is not None:
        counts = vulture_counts(vulture_text)
        total = sum(counts.values())
        run_refs['vulture'] = f'{base}-vulture'
        unused = {
            'slot_ref': 'ref:slot-unused-candidates', 'status': 'measured', 'observed_at': ts,
            'unit': 'candidates', 'reason': None,
            'payload': {'graph_status': 'unqualified', 'candidate_count': total,
                        'validated_count': 0, 'false_positive_count': 0, 'uncertain_count': total,
                        'owner_validation_refs': [], 'graph_qualification_ref': None},
            'source': _source(
                run_refs['vulture'], attempt, 'vulture', versions.get('vulture', 'unknown'),
                UNUSED_SCOPE_VERSION, 'unused-candidates-v1',
                _digest({'producer_sha256': producer_sha, 'min_confidence': 60,
                         'vulture': versions.get('vulture')}),
                _digest({'scope_version': UNUSED_SCOPE_VERSION, 'source_dir': SOURCE_DIR,
                         'consumers': 'root test_*.py files count as uses',
                         'graph': 'unqualified: dynamic dispatch and entry points are not modelled'})),
            'population': {'included_refs': ['ref:inventory-unused-python-candidates'],
                           'excluded_refs': ['ref:unused-findings-outside-package']},
        }
        refs['ref:inventory-unused-python-candidates'] = {'kind': 'artifact-file', 'path': 'evidence/unused-candidates.json'}
        refs['ref:unused-findings-outside-package'] = {'kind': 'artifact-file', 'path': 'evidence/unused-candidates.json'}
        unused_evidence = {'status': 'measured', 'candidates': total, 'by_kind': dict(sorted(counts.items()))}
    metrics['unused_candidates'] = unused
    evidence_files['evidence/unused-candidates.json'] = unused_evidence

    # not measurable here
    ci = _slot('ref:slot-ci-first-attempt', 'unsupported', 'runs', 'scope-unavailable', ts)
    regress = _slot('ref:slot-confirmed-regressions', 'unknown', 'regressions', 'not-collected', ts)
    metrics['ci_first_attempt'] = ci
    metrics['confirmed_regressions'] = regress
    refs['ref:slot-ci-first-attempt'] = {'kind': 'artifact-file', 'path': 'evidence/not-collected.json'}
    refs['ref:slot-confirmed-regressions'] = {'kind': 'artifact-file', 'path': 'evidence/not-collected.json'}
    evidence_files['evidence/not-collected.json'] = {
        'ci_first_attempt': 'unsupported: the v1 contract requires branch main and event push; tokenatlas uses master',
        'confirmed_regressions': 'unknown until an owning maintainer has reviewed a 14-day release cohort'}

    for ref in run_refs.values():
        refs[ref] = {'kind': 'github-run', 'run_id': run_id, 'attempt': attempt}
    snapshot = {
        'contract_version': CONTRACT_VERSION,
        'snapshot_id': f'ref:snap-{stamp}-{commit[:8]}-{run_id}-{attempt}',
        'supersedes_ref': None, 'correction_ref': None,
        'repository': {'owner': OWNER, 'name': NAME},
        'commit': commit, 'observed_at': ts, 'metrics': metrics,
    }
    manifest = {
        'contract_version': CONTRACT_VERSION, 'repo_owner': OWNER, 'repo_name': NAME,
        'commit_sha': commit, 'snapshots': ['snapshots/objective.json'],
        'evidence_index': 'evidence-index.json',
    }
    docs = {
        'manifest.json': manifest,
        'evidence-index.json': {'version': '1.0', 'refs': refs},
        'snapshots/objective.json': snapshot,
    }
    docs.update(evidence_files)
    return docs


def write(out_dir, documents):
    for rel, doc in documents.items():
        target = Path(out_dir) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', required=True, help='output directory for the artifact')
    ap.add_argument('--coverage-json', help='coverage.py JSON report (omit if not run)')
    ap.add_argument('--tests-exit', type=int, default=None, help='exit code of the test run')
    ap.add_argument('--vulture-output', help='vulture output file (omit if not run)')
    ap.add_argument('--vulture-exit', type=int, default=0, help='vulture exit code (0 or 3 are clean runs)')
    ap.add_argument('--coverage-version')
    ap.add_argument('--vulture-version')
    args = ap.parse_args(argv)
    run_id = int(os.environ.get('GITHUB_RUN_ID', '0'))
    attempt = int(os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
    cov_path = Path(args.coverage_json) if args.coverage_json else None
    report = json.loads(cov_path.read_text('utf-8')) if cov_path and cov_path.exists() else None
    vul_path = Path(args.vulture_output) if args.vulture_output else None
    vulture_text = vul_path.read_text('utf-8') if vul_path and vul_path.exists() else None
    docs = build(ROOT, datetime.now(timezone.utc), run_id, attempt, _git_sha(ROOT),
                 coverage_report=report, tests_ok=(args.tests_exit == 0), vulture_text=vulture_text, vulture_exit=args.vulture_exit,
                 versions={'coverage': args.coverage_version, 'vulture': args.vulture_version})
    write(args.out, docs)
    for name, metric in docs['snapshots/objective.json']['metrics'].items():
        print(f"{name}: {metric['status']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
