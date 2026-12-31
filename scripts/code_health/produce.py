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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DIR = 'tokenatlas'
THRESHOLD = 15
ALGORITHM = 'cyclomatic-complexity-v1'
METRIC_VERSION = 'objective-metrics-v1'
SCOPE_VERSION = 'py-package-functions-v1'
COVERAGE_SCOPE_VERSION = 'py-package-lines-v1'
UNUSED_SCOPE_VERSION = 'py-vulture-unqualified-v1'
CI_SCOPE_VERSION = 'ci-first-attempt-master-v1'
REGRESSIONS_SCOPE_VERSION = 'reviewed-release-survey-v1'
CI_WINDOW_DAYS = 28
REGRESSIONS_FRESHNESS_DAYS = 14
EXCEPTS_SCOPE_VERSION = 'py-package-excepts-v1'
ANNOTATIONS_SCOPE_VERSION = 'py-package-annotations-v1'
BOUNDARIES_SCOPE_VERSION = 'py-package-boundaries-v1'
JS_TS_SCOPE_VERSION = 'js-ts-surface-functions-v1'
OVERSIZED_FUNC_LOC = 150
OVERSIZED_MODULE_LOC = 1000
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


def _parse_package_trees(root, source_dir=SOURCE_DIR):
    """Parse every non-test .py file under source_dir once: list of (path, text, ast.Module)."""
    parsed = []
    for path in sorted((root / source_dir).rglob('*.py')):
        if _is_test_path(path.relative_to(root / source_dir)):
            continue
        raw = path.read_text(encoding='utf-8')
        parsed.append((path, raw, ast.parse(raw, filename=str(path))))
    return parsed


def scan_functions(root, source_dir=SOURCE_DIR, trees=None):
    """Return (eligible, above_threshold, parsed_files) for the package source."""
    parsed = _parse_package_trees(root, source_dir) if trees is None else trees
    eligible = above = 0
    for _path, _raw, tree in parsed:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                eligible += 1
                if function_complexity(node) > THRESHOLD:
                    above += 1
    files = len(parsed)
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


def scan_excepts(root, source_dir=SOURCE_DIR, trees=None):
    """Count silent pass/continue and non-reraising broad except handlers in package source."""
    parsed = _parse_package_trees(root, source_dir) if trees is None else trees
    silent = broad_swallow = total = 0
    for _path, _raw, tree in parsed:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            total += 1
            is_silent = len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue))
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ('Exception', 'BaseException'))
            has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(node))
            if is_silent:
                silent += 1
            elif is_broad and not has_raise:
                broad_swallow += 1
    return {
        'value': silent + broad_swallow,
        'silent_pass_continue': silent,
        'broad_swallowing': broad_swallow,
        'total_except_handlers': total,
    }


def scan_annotations(root, source_dir=SOURCE_DIR, trees=None):
    """Count Python functions in package source with parameter or return type annotations."""
    parsed = _parse_package_trees(root, source_dir) if trees is None else trees
    eligible = annotated = ret_ann = param_ann = 0
    for _path, _raw, tree in parsed:
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            eligible += 1
            has_ret = node.returns is not None
            all_args = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            has_param = any(a.annotation is not None for a in all_args) or (
                node.args.vararg is not None and node.args.vararg.annotation is not None
            ) or (
                node.args.kwarg is not None and node.args.kwarg.annotation is not None
            )
            if has_ret:
                ret_ann += 1
            if has_param:
                param_ann += 1
            if has_ret or has_param:
                annotated += 1
    pct = round(100.0 * annotated / eligible, 1) if eligible else 0.0
    return {
        'annotated': annotated,
        'eligible': eligible,
        'return_annotated': ret_ann,
        'param_annotated': param_ann,
        'pct': pct,
    }


def scan_boundaries(root, source_dir=SOURCE_DIR, trees=None):
    """Count cross-module private _ imports and oversized functions/modules in package source."""
    parsed = _parse_package_trees(root, source_dir) if trees is None else trees
    private_imports = funcs_over = max_func_loc = mods_over = 0
    for _path, raw, tree in parsed:
        if len(raw.splitlines()) >= OVERSIZED_MODULE_LOC:
            mods_over += 1
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                loc = (node.end_lineno or node.lineno) - node.lineno + 1
                if loc > max_func_loc:
                    max_func_loc = loc
                if loc >= OVERSIZED_FUNC_LOC:
                    funcs_over += 1
            elif isinstance(node, ast.ImportFrom):
                is_internal = (node.level > 0 and bool(node.module)) or (
                    bool(node.module) and node.module.startswith(source_dir + '.')
                )
                if is_internal:
                    for alias in node.names:
                        if alias.name.startswith('_') and not alias.name.startswith('__'):
                            private_imports += 1
    return {
        'value': private_imports + funcs_over,
        'private_cross_imports': private_imports,
        'functions_over_150_loc': funcs_over,
        'max_function_loc': max_func_loc,
        'modules_over_1000_loc': mods_over,
    }


_JS_FUNC_RE = re.compile(
    r'(?:^|[;\s{(])(?:export\s+)?(?:async\s+)?function\s*[A-Za-z0-9_$]*\s*\([^)]*\)\s*\{'
    r'|(?:const|let|var)\s+[A-Za-z0-9_$]+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>\s*\{',
    re.MULTILINE,
)
_JS_DECISION_RE = re.compile(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?\?|\?(?!\.)')


def _strip_js_strings_and_comments(src):
    out = []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ''
        if ch == '/' and nxt == '/':
            end = src.find('\n', i)
            i = n if end == -1 else end + 1
            out.append('\n')
        elif ch == '/' and nxt == '*':
            end = src.find('*/', i + 2)
            i = n if end == -1 else end + 2
        elif ch in ('"', "'", '`'):
            quote = ch
            i += 1
            while i < n and src[i] != quote:
                if src[i] == '\\':
                    i += 2
                else:
                    i += 1
            i += 1
            out.append(' ')
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _js_functions_complexity(src):
    cleaned = _strip_js_strings_and_comments(src)
    scores = []
    for match in _JS_FUNC_RE.finditer(cleaned):
        start = match.end() - 1  # opening '{'
        depth = 0
        pos = start
        n = len(cleaned)
        while pos < n:
            if cleaned[pos] == '{':
                depth += 1
            elif cleaned[pos] == '}':
                depth -= 1
                if depth == 0:
                    break
            pos += 1
        body = cleaned[start + 1:pos]
        scores.append(1 + len(_JS_DECISION_RE.findall(body)))
    return scores


def scan_js_ts_surface(root):
    """Measure cyclomatic complexity of non-Python JS/TS surfaces (report_template.html, efficiency.js, cloud-ingest/src/*.ts)."""
    sources = []
    report_js_lines = worker_ts_lines = files = 0
    tpl = root / SOURCE_DIR / 'report_template.html'
    if tpl.is_file():
        html = tpl.read_text(encoding='utf-8')
        scripts = re.findall(r'<script\b[^>]*>(.*?)</script>', html, flags=re.S)
        js = '\n'.join(scripts)
        report_js_lines += len(js.splitlines())
        sources.append(js)
        files += 1
    eff = root / SOURCE_DIR / 'efficiency.js'
    if eff.is_file():
        js = eff.read_text(encoding='utf-8')
        report_js_lines += len(js.splitlines())
        sources.append(js)
        files += 1
    worker_dir = root / 'cloud-ingest' / 'src'
    if worker_dir.is_dir():
        for ts_path in sorted(worker_dir.glob('*.ts')):
            ts = ts_path.read_text(encoding='utf-8')
            worker_ts_lines += len(ts.splitlines())
            sources.append(ts)
            files += 1
    scores = [score for src in sources for score in _js_functions_complexity(src)]
    above = sum(1 for s in scores if s > THRESHOLD)
    return {
        'eligible': len(scores),
        'above': above,
        'files': files,
        'report_js_lines': report_js_lines,
        'worker_ts_lines': worker_ts_lines,
    }


def _source(run_ref, attempt, tool, version, scope_version, metric_version, config, scope, language=LANGUAGE):
    return {
        'run_ref': run_ref, 'attempt': attempt,
        'tool': {'name': tool, 'version': version},
        'language': language, 'platform': PLATFORM, 'feature_refs': [],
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


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ci_first_attempt_payload(runs_doc, now, *, branch='master', workflow='release-checks.yml',
                             window_days=CI_WINDOW_DAYS):
    """Aggregate 28-day half-open [now-window, now) attempt-1 push CI runs on `branch`."""
    if isinstance(runs_doc, dict):
        runs = runs_doc.get('workflow_runs')
    elif isinstance(runs_doc, list):
        runs = runs_doc
    else:
        raise ValueError('CI runs document must be a list or contain workflow_runs')
    if not isinstance(runs, list):
        raise ValueError('workflow_runs must be a list')
    lo = now - timedelta(days=window_days)
    passed = failed = cancelled = other = 0
    seen_ids = set()
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError('workflow run entry must be an object')
        if run.get('event') != 'push' or run.get('head_branch') != branch:
            continue
        if run.get('run_attempt', 1) != 1 or run.get('status') != 'completed':
            continue
        created = _parse_iso_utc(run.get('created_at'))
        if created is None or created < lo or created >= now:
            continue
        rid = run.get('id')
        if rid is not None:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
        conclusion = run.get('conclusion')
        if conclusion == 'success':
            passed += 1
        elif conclusion in ('failure', 'timed_out', 'startup_failure'):
            failed += 1
        elif conclusion == 'cancelled':
            cancelled += 1
        else:
            other += 1
    eligible = passed + failed
    pass_rate = round(passed / eligible, 4) if eligible > 0 else None
    return {
        'branch': branch,
        'workflow': workflow,
        'window_days': window_days,
        'window_start': lo.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'window_end': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'total_runs': passed + failed + cancelled + other,
        'eligible_runs': eligible,
        'passed_runs': passed,
        'failed_runs': failed,
        'cancelled_runs': cancelled,
        'pass_rate': pass_rate,
    }


def confirmed_regressions_payload(survey, now, *, max_age_days=REGRESSIONS_FRESHNESS_DAYS):
    """Validate an owner-reviewed 14-day release-cohort regression survey.

    Returns (payload, stale_reason) where payload is None when the survey is stale.
    """
    if not isinstance(survey, dict):
        raise ValueError('regressions survey must be a JSON object')
    if survey.get('reviewer_role') != 'owning-maintainer' or not isinstance(survey.get('reviewer'), str) or not survey['reviewer'].strip():
        raise ValueError('regressions survey requires owning-maintainer reviewer')
    reviewed_at = _parse_iso_utc(survey.get('reviewed_at'))
    if reviewed_at is None:
        raise ValueError('regressions survey requires ISO reviewed_at timestamp')
    window_days = survey.get('window_days', 14)
    if not isinstance(window_days, int) or window_days < 1:
        raise ValueError('window_days must be a positive integer')
    releases = survey.get('releases')
    if not isinstance(releases, list) or not releases:
        raise ValueError('regressions survey requires a non-empty releases list')
    total = 0
    tags = []
    for entry in releases:
        if not isinstance(entry, dict) or not isinstance(entry.get('tag'), str) or not entry['tag']:
            raise ValueError('release entry requires non-empty tag')
        if _parse_iso_utc(entry.get('released_at')) is None:
            raise ValueError(f"release {entry['tag']} requires ISO released_at")
        count = entry.get('confirmed_regressions')
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError(f"release {entry['tag']} confirmed_regressions must be int >= 0")
        total += count
        tags.append(entry['tag'])
    age = now - reviewed_at
    if age > timedelta(days=max_age_days):
        return None, f'stale-review ({age.days}d old > {max_age_days}d freshness window)'
    return {
        'confirmed_regressions': total,
        'releases_reviewed': len(releases),
        'window_days': window_days,
        'reviewed_at': reviewed_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'reviewer': survey['reviewer'].strip(),
        'reviewer_role': 'owning-maintainer',
        'cohort_tags': tags,
    }, None


def build(root, now, run_id, attempt, commit, coverage_report=None, tests_ok=False,
          vulture_text=None, vulture_exit=0, versions=None,
          ci_runs=None, ci_branch='master', ci_workflow='release-checks.yml',
          regressions_survey=None):
    versions = {'coverage': _installed_version('coverage'), 'vulture': _installed_version('vulture'),
                **{k: v for k, v in (versions or {}).items() if v}}
    trees = _parse_package_trees(root)
    eligible, above, files = scan_functions(root, trees=trees)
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

    # ci_first_attempt (TOKEN-310: 28-day half-open window on configured default branch)
    ci = _slot('ref:slot-ci-first-attempt', 'unknown', 'runs', 'not-collected', ts)
    refs['ref:slot-ci-first-attempt'] = {'kind': 'artifact-file', 'path': 'evidence/ci-first-attempt.json'}
    ci_evidence = {'status': 'not-collected', 'branch': ci_branch, 'workflow': ci_workflow}
    if ci_runs is not None:
        try:
            ci_payload = ci_first_attempt_payload(ci_runs, now, branch=ci_branch, workflow=ci_workflow)
        except (ValueError, KeyError, TypeError) as err:
            ci = _slot('ref:slot-ci-first-attempt', 'failed', 'runs', 'incomplete-input', ts)
            ci_evidence = {'status': 'failed', 'cause': str(err)}
        else:
            run_refs['ci'] = f'{base}-ci'
            ci = {
                'slot_ref': 'ref:slot-ci-first-attempt', 'status': 'measured', 'observed_at': ts,
                'unit': 'runs', 'reason': None, 'payload': ci_payload,
                'source': _source(
                    run_refs['ci'], attempt, 'github-actions-api', _tool_version(),
                    CI_SCOPE_VERSION, 'ci-first-attempt-v1',
                    _digest({'producer_sha256': producer_sha, 'branch': ci_branch,
                             'workflow': ci_workflow, 'window_days': CI_WINDOW_DAYS}),
                    _digest({'scope_version': CI_SCOPE_VERSION, 'branch': ci_branch,
                             'event': 'push', 'attempt': 1, 'workflow': ci_workflow})),
                'population': {'included_refs': ['ref:inventory-ci-push-runs'],
                               'excluded_refs': ['ref:scope-ci-retries-and-prs']},
            }
            refs['ref:inventory-ci-push-runs'] = {'kind': 'artifact-file', 'path': 'evidence/ci-first-attempt.json'}
            refs['ref:scope-ci-retries-and-prs'] = {'kind': 'artifact-file', 'path': 'evidence/ci-first-attempt.json'}
            ci_evidence = {'status': 'measured', **ci_payload}
    metrics['ci_first_attempt'] = ci
    evidence_files['evidence/ci-first-attempt.json'] = ci_evidence

    # confirmed_regressions (TOKEN-310: owner-reviewed 14-day release cohort survey)
    regress = _slot('ref:slot-confirmed-regressions', 'unknown', 'regressions', 'not-collected', ts)
    refs['ref:slot-confirmed-regressions'] = {'kind': 'artifact-file', 'path': 'evidence/confirmed-regressions.json'}
    reg_evidence = {'status': 'not-collected'}
    if regressions_survey is not None:
        try:
            reg_payload, stale_reason = confirmed_regressions_payload(regressions_survey, now)
        except (ValueError, KeyError, TypeError) as err:
            regress = _slot('ref:slot-confirmed-regressions', 'failed', 'regressions', 'incomplete-input', ts)
            reg_evidence = {'status': 'failed', 'cause': str(err)}
        else:
            if reg_payload is None:
                regress = _slot('ref:slot-confirmed-regressions', 'unknown', 'regressions', 'stale-review', ts)
                reg_evidence = {'status': 'unknown', 'cause': stale_reason}
            else:
                run_refs['regressions'] = f'{base}-regressions'
                regress = {
                    'slot_ref': 'ref:slot-confirmed-regressions', 'status': 'measured', 'observed_at': ts,
                    'unit': 'regressions', 'reason': None, 'payload': reg_payload,
                    'source': _source(
                        run_refs['regressions'], attempt, 'owning-maintainer-survey', _tool_version(),
                        REGRESSIONS_SCOPE_VERSION, 'confirmed-regressions-v1',
                        _digest({'producer_sha256': producer_sha, 'freshness_days': REGRESSIONS_FRESHNESS_DAYS}),
                        _digest({'scope_version': REGRESSIONS_SCOPE_VERSION, 'reviewer_role': 'owning-maintainer',
                                 'window_days': reg_payload['window_days']})),
                    'population': {'included_refs': ['ref:inventory-reviewed-releases'],
                                   'excluded_refs': ['ref:scope-unreleased-commits']},
                }
                refs['ref:inventory-reviewed-releases'] = {'kind': 'artifact-file', 'path': 'evidence/confirmed-regressions.json'}
                refs['ref:scope-unreleased-commits'] = {'kind': 'artifact-file', 'path': 'evidence/confirmed-regressions.json'}
                reg_evidence = {'status': 'measured', **reg_payload}
    metrics['confirmed_regressions'] = regress
    evidence_files['evidence/confirmed-regressions.json'] = reg_evidence

    for ref in run_refs.values():
        refs[ref] = {'kind': 'github-run', 'run_id': run_id, 'attempt': attempt}

    # Repo-specific custom metrics (TOKEN-312 / HEIM-133)
    custom_run_ref = f'ref:github-run-{run_id}-attempt-{attempt}'
    refs[custom_run_ref] = {'kind': 'github-run', 'run_id': run_id, 'attempt': attempt}
    excepts = scan_excepts(root, trees=trees)
    annotations = scan_annotations(root, trees=trees)
    boundaries = scan_boundaries(root, trees=trees)
    js_ts = scan_js_ts_surface(root)

    def _custom_metric(slot_ref, unit, tool, scope_ver, metric_ver, cfg, scope_obj, inc_ref, exc_refs, payload, language=LANGUAGE):
        return {
            'slot_ref': slot_ref, 'status': 'measured', 'observed_at': ts,
            'unit': unit, 'reason': None, 'payload': payload,
            'source': _source(custom_run_ref, attempt, tool, _tool_version(),
                              scope_ver, metric_ver, _digest(cfg), _digest(scope_obj), language=language),
            'population': {'included_refs': [inc_ref], 'excluded_refs': exc_refs},
        }

    custom_metrics = {
        'silent_except_count': _custom_metric(
            'ref:slot-silent-except-count', 'handlers', 'python-ast-excepts',
            EXCEPTS_SCOPE_VERSION, 'silent-excepts-v1',
            {'producer_sha256': producer_sha, 'count': ['silent_pass_continue', 'broad_swallowing']},
            {'scope_version': EXCEPTS_SCOPE_VERSION, 'source_dir': SOURCE_DIR, 'excluded': ['tests', 'reraising_cleanup']},
            'ref:inventory-python-excepts', ['ref:scope-tests-and-reraises'],
            {'value': excepts['value'], 'details': {
                'silent_pass_continue': excepts['silent_pass_continue'],
                'broad_swallowing': excepts['broad_swallowing'],
                'total_except_handlers': excepts['total_except_handlers'],
            }}),
        'type_annotation_coverage': _custom_metric(
            'ref:slot-type-annotation-coverage', 'functions', 'python-ast-annotations',
            ANNOTATIONS_SCOPE_VERSION, 'type-annotations-v1',
            {'producer_sha256': producer_sha, 'criterion': 'any_param_or_return_annotation'},
            {'scope_version': ANNOTATIONS_SCOPE_VERSION, 'source_dir': SOURCE_DIR, 'excluded': ['tests', 'lambdas']},
            'ref:inventory-python-annotations', ['ref:scope-tests-and-lambdas'],
            {'value': annotations['annotated'], 'denominator': max(1, annotations['eligible']), 'details': {
                'return_annotated': annotations['return_annotated'],
                'param_annotated': annotations['param_annotated'],
                'pct': annotations['pct'],
            }}),
        'module_boundary_debt': _custom_metric(
            'ref:slot-module-boundary-debt', 'findings', 'python-ast-boundaries',
            BOUNDARIES_SCOPE_VERSION, 'module-boundaries-v1',
            {'producer_sha256': producer_sha, 'oversized_func_loc': OVERSIZED_FUNC_LOC, 'oversized_module_loc': OVERSIZED_MODULE_LOC},
            {'scope_version': BOUNDARIES_SCOPE_VERSION, 'source_dir': SOURCE_DIR, 'excluded': ['tests']},
            'ref:inventory-python-boundaries', ['ref:scope-tests-and-lambdas'],
            {'value': boundaries['value'], 'details': {
                'private_cross_imports': boundaries['private_cross_imports'],
                'functions_over_150_loc': boundaries['functions_over_150_loc'],
                'max_function_loc': boundaries['max_function_loc'],
                'modules_over_1000_loc': boundaries['modules_over_1000_loc'],
            }}),
        'non_python_surface_health': _custom_metric(
            'ref:slot-non-python-surface-health', 'functions', 'js-ts-surface-complexity',
            JS_TS_SCOPE_VERSION, 'js-ts-complexity-v1',
            {'producer_sha256': producer_sha, 'threshold': THRESHOLD},
            {'scope_version': JS_TS_SCOPE_VERSION, 'surfaces': ['report_template.html', 'efficiency.js', 'cloud-ingest/src']},
            'ref:inventory-js-ts-surface', [],
            {'value': js_ts['above'], 'denominator': max(1, js_ts['eligible']), 'threshold': THRESHOLD, 'details': {
                'report_js_lines': js_ts['report_js_lines'],
                'worker_ts_lines': js_ts['worker_ts_lines'],
                'files': js_ts['files'],
            }}, language='javascript'),
    }
    for ref_key in (
        'ref:slot-silent-except-count', 'ref:slot-type-annotation-coverage',
        'ref:slot-module-boundary-debt', 'ref:slot-non-python-surface-health',
        'ref:inventory-python-excepts', 'ref:scope-tests-and-reraises',
        'ref:inventory-python-annotations', 'ref:inventory-python-boundaries',
        'ref:inventory-js-ts-surface',
    ):
        refs[ref_key] = {'kind': 'artifact-file', 'path': 'evidence/custom-metrics.json'}
    evidence_files['evidence/custom-metrics.json'] = {
        'silent_except_count': excepts,
        'type_annotation_coverage': annotations,
        'module_boundary_debt': boundaries,
        'non_python_surface_health': js_ts,
    }

    snapshot = {
        'contract_version': CONTRACT_VERSION,
        'snapshot_id': f'ref:snap-{stamp}-{commit[:8]}-{run_id}-{attempt}',
        'supersedes_ref': None, 'correction_ref': None,
        'repository': {'owner': OWNER, 'name': NAME},
        'commit': commit, 'observed_at': ts, 'metrics': metrics,
        'custom_metrics': custom_metrics,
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
    ap.add_argument('--ci-runs-json', help='GitHub Actions workflow runs JSON for ci_first_attempt')
    ap.add_argument('--ci-branch', default='master', help='Default branch for ci_first_attempt (default: master)')
    ap.add_argument('--regressions-json', help='Owner-reviewed release-cohort survey JSON for confirmed_regressions')
    args = ap.parse_args(argv)
    run_id = int(os.environ.get('GITHUB_RUN_ID', '0'))
    attempt = int(os.environ.get('GITHUB_RUN_ATTEMPT', '1'))
    cov_path = Path(args.coverage_json) if args.coverage_json else None
    report = json.loads(cov_path.read_text('utf-8')) if cov_path and cov_path.exists() else None
    vul_path = Path(args.vulture_output) if args.vulture_output else None
    vulture_text = vul_path.read_text('utf-8') if vul_path and vul_path.exists() else None
    ci_path = Path(args.ci_runs_json) if args.ci_runs_json else None
    ci_runs = json.loads(ci_path.read_text('utf-8')) if ci_path and ci_path.exists() else None
    reg_path = Path(args.regressions_json) if args.regressions_json else None
    regressions_survey = json.loads(reg_path.read_text('utf-8')) if reg_path and reg_path.exists() else None
    docs = build(ROOT, datetime.now(timezone.utc), run_id, attempt, _git_sha(ROOT),
                 coverage_report=report, tests_ok=(args.tests_exit == 0), vulture_text=vulture_text, vulture_exit=args.vulture_exit,
                 versions={'coverage': args.coverage_version, 'vulture': args.vulture_version},
                 ci_runs=ci_runs, ci_branch=args.ci_branch, regressions_survey=regressions_survey)
    write(args.out, docs)
    for name, metric in docs['snapshots/objective.json']['metrics'].items():
        print(f"{name}: {metric['status']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
