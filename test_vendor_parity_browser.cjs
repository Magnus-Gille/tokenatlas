/* Browser regression for vendor-surpassing analytics (TOKEN-240..244):
 * - #activity-section: KPI cards, 7d/30d/all + Plugins & Skills / LOC toggles, ranked tables
 * - #quota-history (5h & 7d side-by-side + expandable breakdowns) & #antigravity-buckets (Gemini vs Third-Party)
 * - #analytics metric toggle (Tokens | Cost | Messages/Turns) across model / surface / harness
 * - SV & EN localization, desktop + mobile zero overflow, zero errors, and shared-report redaction safety.
 *
 * Usage:
 *   PLAYWRIGHT_MODULE=/path/to/playwright node test_vendor_parity_browser.cjs [private.html [redacted.html]]
 * When no HTML files are passed, deterministic synthetic fixtures are generated in a temp directory.
 */
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

function generateFixtures() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tokenatlas-vendor-parity-'));
  const script = `
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tokenatlas import pricing, report, view

out_dir = Path(sys.argv[1])
table = pricing.load_prices()
now = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)

def rec(rid, hours_ago, harness, provider, model, origin, session, turn_id, project_id, project_label,
        fresh=2000, read=8000, write=0, out=600, thread_kind='main', parent=None, quota=None):
    return {
        'id': rid,
        'ts': (now - timedelta(hours=hours_ago)).isoformat(),
        'harness': harness, 'provider': provider, 'model': model, 'origin': origin,
        'thread_kind': thread_kind, 'session': session, 'parent_session': parent,
        'turn_id': turn_id, 'project_id': project_id, 'project_label': project_label,
        'tokens': {'fresh_input': fresh, 'cache_read': read, 'cache_write': write, 'output': out, 'reasoning': 120},
        'complete': True, 'id_synthetic': False, 'warnings': [],
        **({'quota': quota} if quota else {}),
    }

codex_q = {
    'plan_type': 'pro',
    'windows': [
        {'minutes': 300, 'used_percent': 62.0, 'resets_at': (now + timedelta(hours=2)).isoformat()},
        {'minutes': 10080, 'used_percent': 41.0, 'resets_at': (now + timedelta(days=3)).isoformat()},
    ],
}
ag_q = {
    'status': 'rejected', 'limit_id': 'gemini', 'reached': 'five_hour',
    'resets_at': (now + timedelta(hours=3)).isoformat(), 'windows': [],
}

records = [
    rec('c1', 26, 'claude', 'anthropic', 'claude-sonnet-5', 'cli', 'private-sess-c1', 't1', '/work/secret-repo', 'secret-repo', fresh=3000, read=12000, write=1000, out=900),
    rec('x1', 3, 'codex', 'openai', 'gpt-6-sol', 'Codex Desktop', 'private-sess-x1', 'tx1', '/work/secret-repo', 'secret-repo', fresh=2500, read=10000, out=800, quota=codex_q),
    rec('x2', 2.5, 'codex', 'openai', 'codex-auto-review', 'codex_exec', 'private-sess-x1', 'tx2', '/work/secret-repo', 'secret-repo', fresh=1500, read=4000, out=300, thread_kind='subagent', parent='private-sess-x1'),
    rec('a1', 2, 'antigravity', 'google', 'gemini-4-neon', 'antigravity-app', 'private-sess-a1', 'ta1', '/work/secret-repo', 'secret-repo', fresh=4000, read=20000, out=1200, quota=ag_q),
    rec('a2', 1, 'antigravity', 'anthropic', 'claude-sonnet-5', 'antigravity-ide', 'private-sess-a2', 'ta2', '/work/secret-repo', 'secret-repo', fresh=1800, read=9000, out=500),
    rec('p1', 1.5, 'pi', 'm5', 'private-secret-model', 'local', 'private-sess-p1', 'tp1', '/work/secret-repo', 'secret-repo', fresh=1200, read=0, out=400),
]

priv = report.build_report(records, {}, timezone_name='UTC', redact=False, table=table, now=now, view=view.defaults())
priv['activity'] = {
    'by': 'day', 'timezone': 'UTC',
    'coverage': {'turns_read': 4, 'turns_sampled': 4, 'turns_total': 5, 'unreadable_turns': 1},
    'totals': {
        'tool_calls': 18, 'plugin_calls': 7, 'skill_calls': 4,
        'lines_added': 142, 'lines_removed': 38, 'net_lines': 104,
        'edits': 6, 'edits_with_lines': 6, 'lines_partial': False,
        'attributed_tokens': 76800, 'attributed_cost': 0.24, 'cost_complete': True,
        'tokens_per_loc': 426.7, 'cost_per_loc': 0.00133,
    },
    'plugins': [
        {'name': 'munin', 'calls': 5, 'turns': 3, 'tokens': 42000, 'cost': 0.14, 'cost_complete': True, 'harnesses': ['claude', 'antigravity']},
        {'name': 'plane', 'calls': 2, 'turns': 1, 'tokens': 16000, 'cost': 0.05, 'cost_complete': True, 'harnesses': ['codex']},
    ],
    'skills': [
        {'name': 'ship-it', 'calls': 3, 'turns': 2, 'tokens': 31000, 'cost': 0.11, 'cost_complete': True, 'harnesses': ['claude']},
        {'name': 'web-perf', 'calls': 1, 'turns': 1, 'tokens': 12000, 'cost': 0.04, 'cost_complete': True, 'harnesses': ['antigravity']},
    ],
    'tools': [
        {'name': 'edit_file', 'calls': 6, 'turns': 3, 'tokens': 38000, 'cost': 0.12, 'cost_complete': True, 'harnesses': ['antigravity', 'claude']},
        {'name': 'apply_patch', 'calls': 4, 'turns': 2, 'tokens': 19000, 'cost': 0.06, 'cost_complete': True, 'harnesses': ['codex']},
    ],
    'loc_by_harness': [
        {'harness': 'antigravity', 'lines_added': 88, 'lines_removed': 20, 'net_lines': 68, 'edits': 3, 'lines_partial': False, 'tokens': 34000, 'cost': 0.12, 'tokens_per_loc': 314.8, 'cost_per_loc': 0.0011},
        {'harness': 'codex', 'lines_added': 54, 'lines_removed': 18, 'net_lines': 36, 'edits': 3, 'lines_partial': False, 'tokens': 24000, 'cost': 0.08, 'tokens_per_loc': 333.3, 'cost_per_loc': 0.0011},
    ],
    'buckets': [
        {'bucket': '2026-12-12', 'tool_calls': 8, 'plugin_calls': 3, 'skill_calls': 2, 'plugins': {'munin': 3}, 'skills': {'ship-it': 2}, 'lines_added': 62, 'lines_removed': 14, 'net_lines': 48, 'edits': 3, 'tokens': 32000, 'cost': 0.10},
        {'bucket': '2026-12-13', 'tool_calls': 10, 'plugin_calls': 4, 'skill_calls': 2, 'plugins': {'munin': 2, 'plane': 2}, 'skills': {'ship-it': 1, 'web-perf': 1}, 'lines_added': 80, 'lines_removed': 24, 'net_lines': 56, 'edits': 3, 'tokens': 44800, 'cost': 0.14},
    ],
    'notes': ['Observed edit tools only.'],
}
(out_dir / 'private.html').write_text(report.render_report(priv), encoding='utf-8')

shared = report.build_report(records, {}, timezone_name='UTC', redact=True, table=table, now=now, view=view.defaults())
(out_dir / 'redacted.html').write_text(report.render_report(shared), encoding='utf-8')
`;
  execFileSync('python3', ['-c', script, dir], {stdio: 'inherit'});
  return [path.join(dir, 'private.html'), path.join(dir, 'redacted.html')];
}

async function openPage(browser, file, viewport, locale) {
  const context = await browser.newContext({viewport, locale});
  await context.route('**/*', route => route.request().url().startsWith('file:') ? route.continue() : route.abort());
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => m.type() === 'error' && errors.push(m.text()));
  await page.goto('file://' + file);
  await page.waitForFunction(() => window.reportReady === true);
  return {context, page, errors};
}

async function assertNoOverflow(page, label) {
  const overflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  assert.ok(overflow.scrollWidth <= overflow.innerWidth + 1, `${label}: horizontal overflow ${overflow.scrollWidth} > ${overflow.innerWidth}`);
}

async function checkPrivate(browser, file) {
  for (const [label, viewport] of [['desktop', {width: 1440, height: 1000}], ['mobile', {width: 390, height: 844}]]) {
    const {context, page, errors} = await openPage(browser, file, viewport, 'en-US');

    // 1. Activity section visible with KPIs, chart, and ranked tables
    assert.equal(await page.locator('#activity-section').isVisible(), true, 'activity section should be visible');
    assert.equal(await page.locator('#activity-kpis .act-kpi').count(), 4, '4 activity KPI cards');
    if (label === 'mobile') {
      // On phones the section starts collapsed behind its header toggle.
      assert.equal(await page.locator('#activity-section.sec-collapsed').count(), 1, 'activity section starts collapsed on mobile');
      await page.locator('#activity-section .sec-toggle').click();
      assert.equal(await page.locator('#activity-section.sec-collapsed').count(), 0, 'toggle expands the activity section');
    }
    const actText = await page.locator('#activity-section').innerText();
    assert.match(actText, /munin/);
    assert.match(actText, /ship-it/);
    assert.match(actText, /edit_file/);
    assert.ok(await page.locator('#activity-chart svg rect').count() >= 2, 'activity chart draws bars');

    // Interactive activity toggles: mode (Plugins & Skills -> Lines of code) and window (7d / 30d / all)
    await page.click('[data-act-mode="loc"]');
    assert.equal(await page.locator('[data-act-mode="loc"]').getAttribute('aria-pressed'), 'true');
    assert.match(await page.locator('#activity-legend').innerText(), /Lines added/);
    await page.click('[data-act-days="7"]');
    assert.equal(await page.locator('[data-act-days="7"]').getAttribute('aria-pressed'), 'true');
    await page.click('[data-act-days="all"]');
    assert.equal(await page.locator('[data-act-days="all"]').getAttribute('aria-pressed'), 'true');
    await page.click('[data-act-mode="plugins_skills"]');

    // 2. Plan usage window history (5h + 7d side-by-side) & Antigravity Gemini vs Third-Party
    assert.equal(await page.locator('#antigravity-buckets').isVisible(), true, 'antigravity buckets visible');
    assert.equal(await page.locator('#antigravity-buckets [data-bucket="gemini"]').count(), 1);
    assert.equal(await page.locator('#antigravity-buckets [data-bucket="third_party"]').count(), 1);
    assert.match(await page.locator('#antigravity-buckets').innerText(), /Gemini models/);
    assert.match(await page.locator('#antigravity-buckets').innerText(), /Third-Party models/);

    assert.equal(await page.locator('#quota-history').isVisible(), true, 'quota history visible');
    assert.equal(await page.locator('#quota-history [data-qh-kind="5h"]').count(), 1);
    assert.equal(await page.locator('#quota-history [data-qh-kind="7d"]').count(), 1);
    const firstDetails = page.locator('#quota-history details.qh-details').first();
    await firstDetails.locator('summary').click();
    assert.equal(await firstDetails.evaluate(d => d.open), true, 'quota history breakdown expands');
    assert.match(await firstDetails.innerText(), /By feature|By surface|Cache read share/);

    // 3. Analytics metric toggle (Tokens | Cost | Messages / Turns)
    await page.click('[data-analytics-metric="turns"]');
    assert.equal(await page.locator('[data-analytics-metric="turns"]').getAttribute('aria-pressed'), 'true');
    assert.equal(await page.locator('#analytics-metric-summary').isVisible(), true);
    assert.match(await page.locator('#analytics-metric-summary').innerText(), /turns/i);
    for (const dim of ['model', 'origin', 'harness']) {
      await page.selectOption('#analytics-group', dim);
      assert.ok(await page.locator('#analytics-chart svg').count() === 1, `turns chart renders for ${dim}`);
    }
    await page.click('[data-analytics-metric="cost"]');
    assert.equal(await page.locator('[data-analytics-metric="cost"]').getAttribute('aria-pressed'), 'true');
    assert.match(await page.locator('#analytics-metric-summary').innerText(), /\$/);
    await page.click('[data-analytics-metric="tokens"]');
    assert.equal(await page.locator('#analytics-metric-summary').isVisible(), false);

    await assertNoOverflow(page, `private-${label}-en`);

    // 4. Switch to Swedish and confirm localized labels + no raw keys
    await page.click('button[data-lang="sv"]');
    assert.match(await page.locator('#activity-title').innerText(), /Verktyg, plugins, skills och kodrader/);
    assert.match(await page.locator('#antigravity-buckets').innerText(), /Gemini mot tredjepartsmodeller/);
    assert.match(await page.locator('#quota-history').innerText(), /Historik för abonnemangsfönster/);
    assert.match(await page.locator('[data-analytics-metric="turns"]').innerText(), /Meddelanden \/ Turer/);
    const bodySv = await page.locator('body').innerText();
    assert.doesNotMatch(bodySv, /\b(?:act_title|qh_title|agb_title|analytics_m_turns)\b/);
    await assertNoOverflow(page, `private-${label}-sv`);

    assert.deepEqual(errors, [], `console/page errors on private-${label}`);
    await context.close();
  }
}

async function checkRedacted(browser, file) {
  const {context, page, errors} = await openPage(browser, file, {width: 1440, height: 1000}, 'en-US');
  assert.equal(await page.locator('#activity-section').isVisible(), false, 'activity hidden in redacted report');
  assert.equal(await page.locator('#quota-history').isVisible(), true, 'quota history still visible in redacted report');
  assert.equal(await page.locator('#antigravity-buckets').isVisible(), true, 'antigravity buckets still visible in redacted report');
  const html = fs.readFileSync(file, 'utf8');
  const body = await page.locator('body').innerText();
  const payload = await page.evaluate(() => JSON.stringify(window.UsageReport.data));
  for (const secret of ['secret-repo', 'private-sess', 'private-secret-model']) {
    assert.equal(body.includes(secret), false, `DOM leaked ${secret}`);
    assert.equal(payload.includes(secret), false, `payload leaked ${secret}`);
    assert.equal(html.includes(secret), false, `HTML leaked ${secret}`);
  }
  await assertNoOverflow(page, 'redacted-desktop-en');
  assert.deepEqual(errors, [], 'console/page errors on redacted');
  await context.close();
}

(async () => {
  const args = process.argv.slice(2).map(f => path.resolve(f));
  const [privFile, redFile] = args.length ? [args[0], args[1]] : generateFixtures();
  const browser = await playwright[process.env.BROWSER || 'chromium'].launch({headless: true});
  try {
    await checkPrivate(browser, privFile);
    if (redFile) await checkRedacted(browser, redFile);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
