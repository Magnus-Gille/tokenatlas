/* Offline DOM regression with synthetic Python fixture. Requires an existing Playwright
 * installation and browser: PLAYWRIGHT_MODULE=/path/to/playwright node test_view_browser.cjs
 * Optional SCREENSHOT_DIR captures subscription/minimal at desktop and phone widths.
 * Capturing screenshots is not a substitute for human visual review. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const zlib = require('node:zlib');
const {execFileSync} = require('node:child_process');
const playwright = require(process.env.PLAYWRIGHT_MODULE || '/usr/local/lib/node_modules/@playwright/test');
const html = execFileSync(process.env.PYTHON || 'python3', ['-c', 'from test_view import browser_fixture; print(browser_fixture())'], {cwd:__dirname, encoding:'utf8', maxBuffer:8*1024*1024});
const presets = JSON.parse(execFileSync(process.env.PYTHON || 'python3', ['-c', 'import json; from tokenatlas.view import PRESETS; print(json.dumps(PRESETS))'], {cwd:__dirname, encoding:'utf8'}));
function withView(view, limitHit=null, mutate=null) {
  return html.replace(/(<script id="report-data"[^>]*>)([^<]+)(<\/script>)/, (_, a, b, c) => {
    const data = JSON.parse(zlib.gunzipSync(Buffer.from(b,'base64')));
    data.lang = 'en';
    data.view = {...data.view, ...view};
    if(limitHit)data.limit_hits = [limitHit];
    if(mutate)mutate(data);
    return a + zlib.gzipSync(Buffer.from(JSON.stringify(data))).toString('base64') + c;
  });
}
(async () => {
  const browser = await playwright[process.env.BROWSER || process.env.BROWSER_NAME || 'chromium'].launch({headless:true});
  const opened = [];
  const cleanupErrors = [];
  async function pageFor(view, width=1440, limitHit=null, mutate=null) {
    const context = await browser.newContext({offline:true, viewport:{width,height:1000}, locale:'en-US'});
    opened.push(context);
    const page = await context.newPage(), errors=[], requests=[];
    page.on('pageerror', e=>errors.push(e.message));
    page.on('request', r=>{if(/^https?:/.test(r.url()))requests.push(r.url())});
    await page.setContent(withView(view, limitHit, mutate), {waitUntil:'load'});
    await page.waitForFunction(()=>window.reportReady===true);
    return {context, page, errors, requests};
  }
  async function closeView(context) {
    const index = opened.indexOf(context);
    if(index >= 0)opened.splice(index,1);
    try {await context.close()} catch (error) {
      const detail = error && error.stack ? error.stack : String(error);
      const message = `context cleanup failed: ${detail}`;
      cleanupErrors.push(message);
      console.error(message);
      process.exitCode = 1;
    }
  }
  const selected = page=>page.evaluate(()=>UsageReport.getSelected().length);
  const ids = page=>page.locator('#view-sections > *').evaluateAll(nodes=>nodes.map(n=>n.id));
  try {
    // An independently selected nested child, non-default order and defaults with
    // a missing project must work at initial render, through translation and reset.
    const {context, page, errors, requests} = await pageFor({sections:['quota-windows','facts','turns','glance'], top:20, money_first:true,
      defaults:{period:'30d',harness:'codex',plan:'team',project_id:'/synthetic/missing'}});
    assert.deepEqual(await ids(page), ['quota-windows','cost-facts','prompts','glance']);
    assert.equal(await page.locator('#limit-hits').count(),0);
    assert.equal(await page.locator('#energy').count(),0);
    assert.equal(await page.locator('#sessions').count(),0);
    assert.equal(await page.locator('#qw-table tr').count(),2);
    assert.equal(await selected(page),0);
    assert.equal(await page.inputValue('#from'),'2026-08-22');
    assert.equal(await page.inputValue('#to'),'2026-09-20');
    assert.equal(await page.inputValue('#harness'),'codex');
    await page.click('[data-lang="sv"]');
    assert.equal(await page.inputValue('#project_id'),'/synthetic/missing');
    assert.equal(await selected(page),0,'translation must not broaden an absent saved filter');
    await page.selectOption('#project_id','');
    assert.equal(await selected(page),15);
    await page.click('[data-lang="en"]');
    assert.equal(await page.inputValue('#project_id'),'');
    assert.equal(await selected(page),15,'cleared filter must stay cleared');
    await page.click('#reset');
    assert.equal(await selected(page),40);
    assert.equal(await page.locator('#top-prompts .prompt-row').count(),20,'saved --top');
    assert.equal(await page.locator('#top-prompts .prompt-row').first().locator('td').first().getAttribute('data-column'),'10','money first retains column role');
    await page.click('[data-lang="sv"]');
    assert.equal(await selected(page),40,'reset filters must not be reapplied by language changes');
    await page.click('#show-everything');
    assert.equal(await page.locator('#limit-hits > #quota-windows').count(),1,'restore original quota nesting');
    assert.equal(await page.locator('#analytics > #token-efficiency').count(),1,'restore original efficiency nesting');
    assert.equal(await page.locator('#glossary').getAttribute('open'),null);
    assert.deepEqual(errors,[]); assert.deepEqual(requests,[]);
    const promptId = await page.evaluate(()=>UsageReport.topPrompts(UsageReport.all,10)[0].id);
    const fallback = 'Top-ranked synthetic turn';
    const limitHit = {
      harness:'codex', at:'2026-09-20T10:00:00+00:00', reached:'five_hour',
      window_minutes:300, resets_at:'2026-09-20T15:00:00+00:00', retries:1,
      prompt:promptId, label:{at:'2026-09-20T10:00:00+00:00', harness:'codex', text:fallback}
    };
    await closeView(context);

    // Empty selection, updates while detached, recovery, then real interactions
    // on controls that previously disappeared. Active styling alone is not enough.
    const hidden = await pageFor({sections:[],defaults:{}});
    const p = hidden.page;
    assert.deepEqual(await ids(p),[]);
    assert.equal(await p.locator('#glance, #cost-facts, #charts, #analytics, #token-efficiency').count(),0);
    assert.ok((await p.locator('#generated').innerText()).length,'global footer is still rendered');
    await p.click('[data-lang="sv"]');
    await p.click('#show-everything');
    const beforeFacts = await p.locator('#ins-period').innerText();
    await p.click('#cost-facts [data-win="all"]');
    assert.equal(await p.locator('#cost-facts [data-win="all"]').getAttribute('aria-pressed'),'true');
    assert.notEqual(await p.locator('#ins-period').innerText(),beforeFacts,'recovered cost window changes results');
    await p.click('[data-gran="hour"]');
    assert.ok(await p.locator('[data-gran="hour"]').evaluate(n=>n.classList.contains('active')));
    assert.match(await p.locator('#chart .bar').first().getAttribute('aria-label'),/10:00/,'recovered chart buckets are hourly');
    await p.click('[data-rank="harness"]');
    assert.equal(await p.locator('#ranking button').count(),2);
    await p.locator('#ranking button').first().click();
    assert.equal(await selected(p),20,'recovered ranking actually selects a harness');
    await p.click('#reset');
    await p.click('[data-analytics-days="7"]');
    assert.equal(await p.locator('[data-analytics-days="7"]').getAttribute('aria-pressed'),'true');
    assert.equal(await p.locator('#analytics-period').getAttribute('data-start'),'2026-09-14');
    assert.equal(await p.locator('#analytics-period').getAttribute('data-end'),'2026-09-20');
    await p.click('[data-lang="en"]');
    assert.equal(await p.locator('#cost-facts [data-win="all"]').innerText(),'All history','recovered controls are translated');
    assert.equal(await selected(p),40);
    assert.deepEqual(hidden.errors,[]); assert.deepEqual(hidden.requests,[]);
    await closeView(hidden.context);

    // A limit hit for a ranked turn must remain readable while the turns
    // section is hidden, then become a working anchor after show-everything.
    const limitsOnly = await pageFor({sections:['limits'],defaults:{}},1440,limitHit);
    try {
      assert.equal(await limitsOnly.page.locator(`#limit-list a[href="#turn-${promptId}"]`).count(),0,
        'initial hidden turns must not receive a broken limit-hit anchor');
      assert.match(await limitsOnly.page.locator('#limit-list').innerText(),new RegExp(fallback),
        'initial hidden turns must retain a readable limit-hit fallback');
      await limitsOnly.page.locator('#harness').dispatchEvent('change');
      assert.equal(await limitsOnly.page.locator(`#limit-list a[href="#turn-${promptId}"]`).count(),0,
        'rerendered hidden turns must not receive a broken limit-hit anchor');
      assert.match(await limitsOnly.page.locator('#limit-list').innerText(),new RegExp(fallback),
        'rerendered hidden turns must retain a readable limit-hit fallback');
      await limitsOnly.page.click('#show-everything');
      const turnAnchor = limitsOnly.page.locator(`#limit-list a[href="#turn-${promptId}"]`);
      assert.equal(await turnAnchor.count(),1,'visible turns should receive a limit-hit anchor');
      assert.equal(await turnAnchor.evaluate(anchor=>{
        const target=document.querySelector(anchor.getAttribute('href'));
        return Boolean(target && target.isConnected);
      }),true,'limit-hit anchor should target a connected turn card');
    } finally {await closeView(limitsOnly.context)}

    // TOKEN-202: answer, subscriptions and environment are sections, and the answer panel's links follow the hidden sections.
    const empty = await pageFor({sections:[],defaults:{}});
    try {
      assert.equal(await empty.page.locator('#answer, #subscriptions, #environment').count(),0,'empty view hides the answer, subscriptions and environment blocks');
      assert.deepEqual(empty.errors,[]);
    } finally {await closeView(empty.context)}
    const answerOnly = await pageFor({sections:['answer'],defaults:{}});
    try {
      assert.equal(await answerOnly.page.locator('#answer a[href^="#turn-"]').count(),0,'no turn links without the turns section');
      assert.equal(await answerOnly.page.locator('#answer-turns-more').evaluate(n=>n.classList.contains('hidden')),true);
      assert.equal(await answerOnly.page.locator('#answer-projects-more').evaluate(n=>n.classList.contains('hidden')),true);
      assert.ok(await answerOnly.page.locator('#answer-turns li').count()>0,'the top turns are still listed as text');
      assert.deepEqual(answerOnly.errors,[]);
    } finally {await closeView(answerOnly.context)}
    const answerTurns = await pageFor({sections:['answer','turns'],top:1,defaults:{}});
    try {
      assert.equal(await answerTurns.page.locator('#answer a[href^="#turn-"]').count(),1,'only the one rendered turn card is linked');
      assert.equal(await answerTurns.page.locator('#answer-turns-more').evaluate(n=>n.classList.contains('hidden')),false);
      for(const href of await answerTurns.page.locator('#answer a[href^="#turn-"]').evaluateAll(a=>a.map(x=>x.getAttribute('href').slice(1))))
        assert.equal(await answerTurns.page.evaluate(id=>!!document.getElementById(id),href),true,'turn link target exists');
      assert.deepEqual(answerTurns.errors,[]);
    } finally {await closeView(answerTurns.context)}
    const subsOnly = await pageFor({sections:['subscriptions','environment'],defaults:{}});
    try {
      assert.deepEqual(await ids(subsOnly.page),['subscriptions','environment']);
      assert.equal(await subsOnly.page.locator('#answer, #glance').count(),0);
      assert.deepEqual(subsOnly.errors,[]);
    } finally {await closeView(subsOnly.context)}

    // Codex review of #200: the Subscriptions focus must work inside a saved view and must not blank a view that excludes it.
    const focusIn = await pageFor({sections:['facts','subscriptions'],defaults:{}});
    try {
      await focusIn.page.click('header [data-view="subscriptions"]');
      assert.equal(await focusIn.page.locator('#subscriptions').isVisible(),true,'subscriptions visible in focus mode');
      assert.equal(await focusIn.page.locator('#cost-facts').isVisible(),false,'other sections are hidden in focus mode');
      assert.equal(await focusIn.page.locator('#view-sections').isVisible(),true,'the wrapper holding subscriptions stays visible');
      assert.deepEqual(focusIn.errors,[]);
    } finally {await closeView(focusIn.context)}
    // TOKEN-217: Cache spend keeps its own period buttons when Cost facts is hidden from the view.
    const cacheOnly = await pageFor({sections:['cache-spend'],defaults:{}});
    try {
      assert.equal(await cacheOnly.page.locator('#cost-facts').count(),0);
      assert.equal(await cacheOnly.page.locator('#cache-spend').isVisible(),true,'fixture has Claude cache data');
      const all = cacheOnly.page.locator('#cache-spend [data-win="all"]');
      assert.equal(await all.isVisible(),true,'cache spend shows its own period buttons');
      await all.click();
      assert.equal(await all.getAttribute('aria-pressed'),'true');
      assert.deepEqual(cacheOnly.errors,[]);
    } finally {await closeView(cacheOnly.context)}
    // Codex review of #203: older-only Claude data in a Cache-spend-only view keeps the section and period buttons, with an empty message for the empty window.
    const oldOnly = await pageFor({sections:['cache-spend'],defaults:{}}, 1440, null, data=>{
      const w30 = data.cache_spend.windows.find(w=>w.id==='30d');
      w30.applicable = {...w30.applicable, requests:0, priced_requests:0, unpriced_requests:0};
      assert.ok(data.cache_spend.windows.find(w=>w.id==='all').applicable.requests>0);
    });
    try {
      assert.equal(await oldOnly.page.locator('#cost-facts').count(),0);
      assert.equal(await oldOnly.page.locator('#cache-spend').isVisible(),true,'section stays visible when only the all-history window has data');
      assert.equal(await oldOnly.page.locator('#cs-body article').count(),0);
      assert.match(await oldOnly.page.locator('#cs-period').innerText(),/No eligible Claude requests in the selected window/);
      const all = oldOnly.page.locator('#cache-spend [data-win="all"]');
      await all.click();
      assert.equal(await all.getAttribute('aria-pressed'),'true');
      assert.ok(await oldOnly.page.locator('#cs-body article').count()>0,'all history shows the cards');
      assert.deepEqual(oldOnly.errors,[]);
    } finally {await closeView(oldOnly.context)}
    // Codex review of #203: the TTL card shows its comparable/unpriced coverage and qualifies the winner when incomplete.
    const partial = await pageFor({sections:['cache-spend'],defaults:{}}, 1440, null, data=>{
      for(const w of data.cache_spend.windows)Object.assign(w.ttl_what_if,{priced_requests:2,unpriced_requests:1,cheaper:'5m',saving_1h_vs_5m_usd:0.5,cost_5m_usd:1,cost_1h_usd:1.5});
    });
    try {
      await partial.page.locator('#cache-spend [data-win="all"]').click();
      const card = partial.page.locator('#cs-body article', {hasText:'What if the cache TTL'});
      const text = await card.innerText();
      assert.match(text,/Comparable requests: 2\. Excluded requests: 1\./);
      assert.match(text,/comparable requests only/);
      assert.deepEqual(partial.errors,[]);
    } finally {await closeView(partial.context)}
    const equalSubset = await pageFor({sections:['cache-spend'],defaults:{}}, 1440, null, data=>{
      for(const w of data.cache_spend.windows)Object.assign(w.ttl_what_if,{priced_requests:2,unpriced_requests:1,cheaper:'equal',saving_1h_vs_5m_usd:0,cost_5m_usd:1,cost_1h_usd:1});
    });
    try {
      await equalSubset.page.locator('#cache-spend [data-win="all"]').click();
      assert.match(await equalSubset.page.locator('#cs-body article', {hasText:'What if the cache TTL'}).innerText(),/Equal for comparable requests only/);
      assert.deepEqual(equalSubset.errors,[]);
    } finally {await closeView(equalSubset.context)}
    const staleView = await pageFor({sections:['subscriptions'],defaults:{}});
    try {
      assert.equal(await staleView.page.locator('#subscriptions').evaluate(n=>n.classList.contains('quota-stale-section')),true,'no fresh reading: the section is marked stale inside a saved view');
      assert.ok((await staleView.page.locator('#subscriptions-title').getAttribute('data-stale')),'stale heading marker');
      assert.deepEqual(staleView.errors,[]);
    } finally {await closeView(staleView.context)}
    const focusOut = await pageFor({sections:presets.minimal,defaults:{}});
    try {
      assert.equal(await focusOut.page.locator('header [data-view="subscriptions"]').isVisible(),false,'no subscriptions navigation without the section');
      await focusOut.page.evaluate(()=>{location.hash='#subscriptions'});
      await focusOut.page.waitForTimeout(100);
      assert.equal(await focusOut.page.evaluate(()=>document.body.classList.contains('quota-focus')),false);
      assert.equal(await focusOut.page.locator('#view-sections').isVisible(),true,'the report is not blanked');
      assert.deepEqual(focusOut.errors,[]);
    } finally {await closeView(focusOut.context)}

    // Preset layout and horizontal overflow checks at desktop and phone width.
    const domIds = {'limits':'limit-hits','facts':'cost-facts','turns':'prompts'};
    for(const preset of ['subscription','minimal'])for(const width of [1440,390]){
      const test = await pageFor({sections:presets[preset],defaults:{}},width);
      try {
        assert.deepEqual(await ids(test.page),presets[preset].map(id=>domIds[id]||id));
        assert.equal(await test.page.locator('#energy, #cache-section').count(),0);
        assert.equal(await selected(test.page),40);
        assert.ok(await test.page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),`${preset} overflows at ${width}`);
        if(process.env.SCREENSHOT_DIR){fs.mkdirSync(process.env.SCREENSHOT_DIR,{recursive:true});await test.page.screenshot({path:path.join(process.env.SCREENSHOT_DIR,`${preset}-${width}.png`),fullPage:true})}
        assert.deepEqual(test.errors,[]); assert.deepEqual(test.requests,[]);
      } finally {await closeView(test.context)}
    }
    console.log('PASS: saved view initial render, defaults, missing values, clear, translation, nested child, empty selection, recovery interactions, presets at 1440/390');
  } finally {
    for(const context of [...opened])await closeView(context);
    try {await browser.close()} catch (error) {
      const detail = error && error.stack ? error.stack : String(error);
      const message = `browser cleanup failed: ${detail}`;
      cleanupErrors.push(message);
      console.error(message);
      process.exitCode = 1;
    }
  }
})().catch(error=>{console.error(error);process.exitCode=1});
