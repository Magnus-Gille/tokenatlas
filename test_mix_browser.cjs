/* Focused browser regression for the token-mix bar and the share next to each ranking row (TOKEN-226).
 * Usage: PLAYWRIGHT_MODULE=/path/to/playwright node test_mix_browser.cjs report.html [more-reports.html ...]
 * Each report is checked; a report with priced requests checks the cost shares, one without checks that nothing unpriced shows as $0.00 or 0%.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const zlib = require('node:zlib');
const files = process.argv.slice(2).map(f => path.resolve(f));
// the same report with every price removed: nothing is priced, so a cost share is undefined and must not read as $0.00 or 0%
function unpriced(file) {
  const html = fs.readFileSync(file, 'utf8').replace(/(<script id="report-data" type="application\/octet-stream\+base64">)([A-Za-z0-9+/=]+)(<\/script>)/, (_, open, b64, close) => {
    const data = JSON.parse(zlib.gunzipSync(Buffer.from(b64, 'base64')).toString('utf8'));
    data.columns.price = data.columns.price.map(() => null);
    return open + zlib.gzipSync(Buffer.from(JSON.stringify(data))).toString('base64') + close;
  });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tokenatlas-mix-'));
  const out = path.join(dir, 'unpriced.html');
  fs.writeFileSync(out, html);
  return out;
}
async function check(browser, file) {
  const context = await browser.newContext({viewport: {width: 1440, height: 1000}, locale: 'en-US'});
  // WebKit's simulated offline mode rejects file: navigation: block every network URL instead.
  await context.route('**/*', route => route.request().url().startsWith('file:') ? route.continue() : route.abort());
  const page = await context.newPage(), errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => m.type() === 'error' && errors.push(m.text()));
  await page.goto('file://' + file);
  await page.waitForFunction(() => window.reportReady === true);
  const mix = async () => page.evaluate(() => ({hidden: document.getElementById('mix').hidden, widths: [...document.querySelectorAll('#mix-bar span')].map(s => parseFloat(s.style.width)), label: document.getElementById('mix-bar').getAttribute('aria-label'), head: document.querySelector('#mix .mix-head').textContent}));
  const all = await mix();
  assert.equal(all.hidden, false);
  assert.ok(all.widths.length >= 1 && all.widths.length <= 4);
  assert.ok(Math.abs(all.widths.reduce((a, b) => a + b, 0) - 100) < 0.01, 'segments add up to the four kinds');
  assert.match(all.label, /Input|Cache/);
  assert.match(all.head, /Token mix.*known/);
  assert.ok(await page.locator('#mix-legend li').count() >= all.widths.length, 'every drawn segment has a legend entry (a zero category keeps its legend entry but draws no segment)');
  assert.ok(all.widths.every(w => w > 0), 'no zero-width segments');
  const dots = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll('#mix-legend li')].map(li => [li.textContent.replace(/\s[\d.,]+\s?%$/, ''), getComputedStyle(li.querySelector('i')).backgroundColor])));
  if (dots['Cache read']) assert.equal(dots['Cache read'], 'rgb(103, 170, 160)', 'cache read keeps the timeline teal');
  if (dots['Cache write']) assert.equal(dots['Cache write'], 'rgb(223, 182, 93)', 'cache write keeps the timeline gold');
  assert.equal(await page.locator('#kpis #mix').count(), 1, 'the mix lives inside the kpis section node');
  const rows = await page.locator('#ranking .rank-row .line').evaluateAll(n => n.map(x => x.textContent));
  assert.ok(rows.length > 0);
  assert.ok(rows.every(t => /\d%$/.test(t)), 'every ranking row shows its share: ' + rows.join(' | '));
  const priced = await page.evaluate(() => UsageReport.getSelected().some(r => r.cost != null && !r.id_synthetic));
  await page.click('[data-metric="cost"]');
  assert.equal(await page.locator('[data-metric="cost"]').getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('[data-metric="tokens"]').getAttribute('aria-pressed'), 'false');
  const costRows = await page.locator('#ranking .rank-row .line').evaluateAll(n => n.map(x => x.textContent));
  assert.ok(costRows.length > 0);
  if (priced) {
    const shares = await page.locator('#ranking .rank-row .pct:not(.sub)').allInnerTexts();
    const sum = shares.reduce((n, x) => n + (x.startsWith('<') ? 0 : parseFloat(x.replace(',', '.'))), 0);
    assert.ok(Math.abs(sum - 100) < 1.5, 'cost shares add up to about 100%: ' + shares.join(' | '));
    assert.ok(costRows.some(t => /\$[\d.,]+/.test(t)), 'priced rows show list price: ' + costRows.join(' | '));
  } else {
    // a group with nothing priced is "Unpriced", never $0.00 or 0.0%
    assert.ok(costRows.every(t => /Unpriced|Oprissatt/.test(t) && !/\$0[.,]00|(?<![\d.,])0[.,]0\s?%(?! of tokens)/.test(t)), 'unpriced fixture: ' + costRows.join(' | '));
    assert.equal(await page.locator('#ranking .rank-row .pct:not(.sub)').count(), 0, 'no percentage for an undefined cost share');
  }
  await page.click('[data-metric="output"]');
  assert.ok((await page.locator('#ranking .rank-row .line').allInnerTexts()).every(t => !t.includes('$')), 'output ranking has no money');
  assert.equal(await page.locator('[data-metric="output"]').getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('[data-metric].active').getAttribute('data-metric'), 'output');
  await page.click('[data-metric="tokens"]');
  await page.click('[data-lang="sv"]');
  assert.match((await mix()).head, /Tokenmix/);
  assert.match(await page.locator('#ranking .rank-row .pct').first().innerText(), /\d %$/);
  assert.deepEqual(errors, []);
  await context.close();
}
(async () => {
  const browser = await playwright[process.env.BROWSER || 'chromium'].launch({headless: true});
  try { for (const file of [...files, unpriced(files[0])]) await check(browser, file); } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
