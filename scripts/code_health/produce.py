#!/usr/bin/env python3
"""Build the Heimdall Code Health artifact directory (contract v1) for tokenatlas.

TOKEN-306: only ``complex_functions`` is measured (stdlib ``ast``, cyclomatic
complexity per ``def``/``async def`` in the ``tokenatlas`` package). The other
four slots are reported as ``unknown / not-collected`` (TOKEN-307).

The output directory holds manifest.json, evidence-index.json,
snapshots/objective.json and the two evidence files. It contains only counts
and hashes: no paths of user data, no content from sessions.
"""
import argparse
import ast
import hashlib
import json
import os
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
LANGUAGE = 'python'
PLATFORM = 'linux-x64'
OWNER, NAME = 'Magnus-Gille', 'tokenatlas'
CONTRACT_VERSION = '1.0'

UNKNOWN_SLOTS = (
    ('unused_candidates', 'ref:slot-unused-candidates', 'candidates'),
    ('coverage', 'ref:slot-coverage', 'lines'),
    ('ci_first_attempt', 'ref:slot-ci-first-attempt', 'runs'),
    ('confirmed_regressions', 'ref:slot-confirmed-regressions', 'regressions'),
)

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


def build(root, now, run_id, attempt, commit):
    eligible, above, files = scan_functions(root)
    ts = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    stamp = now.strftime('%Y%m%d')
    run_ref = f'ref:collection-gha-{run_id}-attempt-{attempt}-complexity'
    config_digest = _digest({
        'producer_sha256': _sha256_bytes(Path(__file__).read_bytes()),
        'threshold': THRESHOLD, 'algorithm': ALGORITHM,
    })
    scope_digest = _digest({
        'scope_version': SCOPE_VERSION, 'source_dir': SOURCE_DIR,
        'kinds': ['FunctionDef', 'AsyncFunctionDef'], 'excluded': ['tests', 'lambdas'],
    })
    complexity = {
        'slot_ref': 'ref:slot-complex-functions', 'status': 'measured',
        'observed_at': ts, 'unit': 'functions',
        'source': {
            'run_ref': run_ref, 'attempt': attempt,
            'tool': {'name': 'python-ast-complexity', 'version': _tool_version()},
            'language': LANGUAGE, 'platform': PLATFORM, 'feature_refs': [],
            'metric_version': METRIC_VERSION, 'scope_version': SCOPE_VERSION,
            'config_digest': {'algorithm': 'sha256', 'value': config_digest},
            'scope_digest': {'algorithm': 'sha256', 'value': scope_digest},
        },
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
    for metric, slot_ref, unit in UNKNOWN_SLOTS:
        metrics[metric] = {
            'slot_ref': slot_ref, 'status': 'unknown', 'reason': 'not-collected',
            'observed_at': ts, 'unit': unit, 'source': None, 'population': None,
            'payload': None,
        }
    snapshot = {
        'contract_version': CONTRACT_VERSION,
        'snapshot_id': f'ref:snap-{stamp}-{commit[:8]}-{run_id}-{attempt}',
        'supersedes_ref': None, 'correction_ref': None,
        'repository': {'owner': OWNER, 'name': NAME},
        'commit': commit, 'observed_at': ts, 'metrics': metrics,
    }
    refs = {
        'ref:slot-complex-functions': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
        'ref:inventory-python-functions': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
        'ref:scope-tests-and-lambdas': {'kind': 'artifact-file', 'path': 'evidence/complexity.json'},
        run_ref: {'kind': 'github-run', 'run_id': run_id, 'attempt': attempt},
    }
    for _metric, slot_ref, _unit in UNKNOWN_SLOTS:
        refs[slot_ref] = {'kind': 'artifact-file', 'path': 'evidence/not-collected.json'}
    evidence = {'algorithm': ALGORITHM, 'threshold': THRESHOLD, 'files': files,
                'eligible_functions': eligible, 'above_threshold_functions': above,
                'included': 'def and async def in the tokenatlas package',
                'excluded': 'tests, conftest, lambdas'}
    not_collected = {'status': 'not-collected', 'slots': [m for m, _r, _u in UNKNOWN_SLOTS],
                     'follow_up': 'TOKEN-307'}
    manifest = {
        'contract_version': CONTRACT_VERSION, 'repo_owner': OWNER, 'repo_name': NAME,
        'commit_sha': commit, 'snapshots': ['snapshots/objective.json'],
        'evidence_index': 'evidence-index.json',
    }
    return {
        'manifest.json': manifest,
        'evidence-index.json': {'version': '1.0', 'refs': refs},
        'snapshots/objective.json': snapshot,
        'evidence/complexity.json': evidence,
        'evidence/not-collected.json': not_collected,
    }


def write(out_dir, documents):
    for rel, doc in documents.items():
        target = Path(out_dir) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(doc, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', required=True, help='output directory for the artifact')
    args = ap.parse_args(argv)
    run_id = int(os.environ.get('GITHUB_RUN_ID', '0'))
    attempt = int(os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
    docs = build(ROOT, datetime.now(timezone.utc), run_id, attempt, _git_sha(ROOT))
    write(args.out, docs)
    metric = docs['snapshots/objective.json']['metrics']['complex_functions']['payload']
    print(f"complex_functions: {metric['above_threshold_functions']}/{metric['eligible_functions']} above {THRESHOLD}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
