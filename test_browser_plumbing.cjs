const assert = require('node:assert/strict');
const {loadApp, flush, runTest} = require('./browser_harness.cjs');

const dash = () => {
  const app = loadApp();
  app.loadTraces = () => assert.fail('unexpected loadTraces');
  app.run('renderPage = renderHeader = () => {}; element("issues-pop").hidden = true;');
  return app;
};

runTest(async () => {
  // request(): proxy errors, auth, empty body, timeout, network, structured 409
  const rApp = dash();
  for (const [fn, route, body, check] of [
    [async () => new Response('<h1>Bad</h1>', {status: 502}), '/api/status', undefined, e => e.status === 502 && /hub|gateway/i.test(e.message) && !/JSON|Unexpected/.test(e.message)],
    [async () => new Response('', {status: 403}), '/api/status', undefined, e => e.status === 403 && /Tailscale|authorized/i.test(e.message)],
    [async () => new Response(''), '/api/status', undefined, /empty|response/i],
    [async () => { throw Object.assign(new Error('aborted'), {name: 'TimeoutError'}); }, '/api/refresh', {}, /timed out/i],
    [async () => { throw new TypeError('Failed to fetch'); }, '/api/status', undefined, /connection|Tailscale/i],
    [async () => new Response('{"error":"Changed."}', {status: 409}), '/api/models', {}, e => e.status === 409 && e.message === 'Changed.'],
  ]) { rApp.fetch = fn; await assert.rejects(rApp.request(route, body), check); }

  // refresh(true): shared reads, generation invalidation, mid-pause overlay
  const sApp = dash(), sReqs = sApp.queue();
  const s1 = sApp.refresh(true), s2 = sApp.refresh(true);
  assert.equal(sReqs.length, 1);
  sApp.run('++refreshGeneration; connectionLost = true; pendingPause.set("a", true)');
  const sCur = sApp.refresh(true); assert.equal(sReqs.length, 2);
  sReqs[1].resolve({accounts: [{id: 'a', provider: 'codex', enabled: true}], marker: 'current'}); await sCur;
  sReqs[0].resolve({accounts: [], marker: 'old'}); await Promise.all([s1, s2]);
  assert.equal(sApp.run('snapshot.marker'), 'current');
  assert.equal(sApp.run('connectionLost'), false);
  assert.equal(sApp.run('accountState(findAccount("a"))'), 'paused');

  // A restarted hub's empty status keeps the last accounts; the proxy is only down once a pass has failed
  const rsApp = dash();
  for (const [reply, proxyDown] of [
    [{accounts: [{id: 'a', provider: 'codex', enabled: true, available: true}], models: {}, proxy_ok: true, updated_at: 5, passes_done: 9}, false],
    [{accounts: [], models: {}, proxy_ok: false, updated_at: null, passes_done: 0}, false],
    [{accounts: [], models: {}, proxy_ok: false, updated_at: null, passes_done: 1}, true],
  ]) {
    rsApp.request = async () => reply; await rsApp.refresh(true);
    assert.deepEqual([rsApp.run('accounts().length'), rsApp.run('issues().some(i => /reach the proxy/.test(i.title))')], [1, proxyDown]);
  }

  // refresh(): status renders before slow secondary reads and shares them
  const fApp = dash(), fPend = [];
  fApp.request = r => r === '/api/status' ? Promise.resolve({accounts: [], trace_storage_ok: true}) : new Promise(res => fPend.push(res));
  const f1 = fApp.refresh(); await flush();
  assert.ok(fApp.run('snapshot')); assert.equal(fPend.length, 2);
  const f2 = fApp.refresh(); await flush(); assert.equal(fPend.length, 2);
  fPend.forEach(res => res({clients: []})); await Promise.all([f1, f2]);

  // settle(): false on timeout, true once pass completes
  const tApp = dash(); let now = Date.now();
  tApp.Date = class extends Date { static now() { return now; } };
  tApp.setTimeout = (cb, ms) => { now += ms; cb(); };
  tApp.refresh = async () => true;
  tApp.run('snapshot = {passes_done: 1}'); assert.equal(await tApp.settle(2), false);
  tApp.run('snapshot.passes_done = 2'); assert.equal(await tApp.settle(2), true);

  // notice(): coexistence, timer expiry vs error persistence, focus pause
  const nApp = dash(), box = nApp.el('notice');
  nApp.notice('Saved.', 'success'); nApp.notice('Could not save.', 'error');
  const saved = box.children[0];
  saved.children[1].focus(); saved.handlers.focusin(); saved.handlers.pointerleave();
  assert.equal(nApp.timers.size, 0);
  nApp.document.activeElement = nApp.document.body; saved.handlers.focusout();
  assert.equal(nApp.timers.size, 1);
  for (const cb of [...nApp.timers.values()]) cb();
  assert.doesNotMatch(box.textContent, /Saved\./); assert.match(box.textContent, /Could not save\./);
  box.children[0].children.find(c => c.handlers?.click).handlers.click();
  assert.doesNotMatch(box.textContent, /Could not save\./);

  // queueRefresh() double-submit guard & stale trace deep link
  const qApp = dash(), qReqs = qApp.queue();
  const poolBtn = qApp.el('refresh-pool'), modBtn = qApp.el('refresh');
  const qr = qApp.queueRefresh({currentTarget: poolBtn});
  await qApp.queueRefresh({currentTarget: modBtn}); assert.equal(qReqs.length, 1);
  qReqs.shift().reject(new Error('Hub is unavailable.')); await qr;
  assert.equal(poolBtn.getAttribute('aria-busy'), null); assert.equal(modBtn.getAttribute('aria-busy'), null);
  assert.match(qApp.el('notice').textContent, /Hub is unavailable/);
  let opened = 0, traceLoads = 0;
  qApp.loadTraces = () => { traceLoads++; }; qApp.showDetail = () => { opened++; };
  qApp.selectPage('traces/slow-trace'); qApp.selectPage('models'); qApp.selectPage('pool');
  qReqs.shift().resolve({trace_id: 'slow-trace'}); await flush();
  assert.equal(traceLoads, 1); assert.equal(opened, 0);

  // models: stale 409 revision retry & pending fallback blocks second write
  const mApp = loadApp(), mReqs = mApp.queue(), anchors = []; let refreshes = 0;
  mApp.run('page = "models"; snapshot = {model_revision: "r1", models: {codex: [{slug: "model-a", display_name: "Model A", enabled: false}]}, speed_policy: {}};');
  mApp.renderModels = id => anchors.push(id);
  mApp.refresh = () => (++refreshes === 1 && mApp.run('snapshot.model_revision = "r2"'), Promise.resolve());
  const toggle = new mApp.Element('button');
  toggle.setAttribute('id', 'model-codex-model-a'); toggle.setAttribute('aria-checked', 'false');
  mApp.toggleModel('codex', 'model-a', {display_name: 'Model A'}, toggle);
  assert.equal(mApp.run("pendingModels.get('codex/model-a')"), true);
  await flush(); assert.equal(mReqs[0].body.revision, 'r1');
  mReqs.shift().reject(Object.assign(new Error('stale'), {status: 409})); await flush();
  assert.equal(mReqs[0].body.revision, 'r2');
  mReqs.shift().resolve({revision: 'r3'}); await mApp.run('modelQueue');
  assert.equal(mApp.run('snapshot.model_revision'), 'r3');
  assert.deepEqual(anchors, ['model-codex-model-a', 'model-codex-model-a']);
  mApp.run('snapshot.speed_policy = {editable: true, ultrafast_fallback: true}');
  const fb = mApp.setFallback(false); await mApp.setFallback(true);
  assert.equal(mReqs.length, 1);
  mReqs.shift().reject(new Error('unavailable')); await fb;
  assert.equal(mApp.run('snapshot.speed_policy.ultrafast_fallback'), true);

  // traces: debounced search, empty state, stale response ignored
  const zApp = loadApp(), zReqs = zApp.queue(), rows = zApp.el('trace-rows'), model = zApp.el('trace-model');
  zApp.run('snapshot = {trace_storage_ok: true}; page = "traces";');
  model.value = 'gpt'; zApp.scheduleTraceSearch();
  model.value = 'gpt-4'; zApp.scheduleTraceSearch();
  for (const cb of [...zApp.timers.values()]) cb();
  assert.equal(zReqs.length, 1); assert.match(zReqs[0].route, /model=gpt-4/);
  zReqs.shift().resolve([]); await flush();
  assert.equal(rows.children[0].children[0].textContent, 'No matching traces.');
  const stale = zApp.loadTraces(false), staleReq = zReqs.shift();
  const cur = zApp.loadTraces(false); zReqs.shift().resolve([{trace_id: 'new', path: '/new'}]); await cur;
  staleReq.resolve([{trace_id: 'stale', path: '/stale'}]); await stale;
  assert.equal(rows.children.at(-1).dataset.trace, 'new');

  // Lossless memory bounds: >2 MiB detail copy & expand without truncation, closeDetail frees detailRaw & DOM,
  // notices cap at 10 preserving errors over non-errors, activityCache LRU capped at 20,
  // windowed trace pagination keeps full traceItems while bounding rendered <tr>s <= 120 and clears on tab leave
  const dApp = dash(), dReqs = dApp.queue();
  let copied = '';
  dApp.navigator = {clipboard: {writeText: async text => { copied = text; }}};
  dApp.el('detail-code').append(new dApp.Element('span'));
  dApp.el('detail-code').lastElementChild = dApp.el('detail-code').children[0];
  const bigBody = 'A'.repeat(2400000) + 'TAIL-END';
  const opening = dApp.showDetail({trace_id: 'big', status: 200, model: 'm', path: '/v1', started_at: 1000});
  dReqs.shift().resolve({trace: `=== REQUEST BODY ===\n${bigBody}`});
  await opening;
  assert.equal(dApp.run('detailSections.size'), 1);
  assert.equal(dApp.run('detailRaw.length'), `=== REQUEST BODY ===\n${bigBody}`.length);
  const pre = dApp.el('trace-body').querySelector('pre');
  assert.ok(pre.textContent.length < 210000 && pre.textContent.endsWith('\n…'));
  const copyBtn = dApp.el('trace-body').querySelector('.copy-sec');
  await copyBtn.handlers.click({preventDefault() {}});
  assert.equal(copied.length, bigBody.length);
  assert.ok(copied.endsWith('TAIL-END'));
  const expandBtn = dApp.el('trace-body').querySelectorAll('button').find(b => b.textContent === 'Show all');
  expandBtn.handlers.click({preventDefault() {}});
  assert.equal(pre.textContent.length, bigBody.length);
  assert.ok(pre.textContent.endsWith('TAIL-END'));
  dApp.closeDetail();
  assert.equal(dApp.run('detailRaw'), '');
  assert.equal(dApp.run('detailSections.size'), 0);
  assert.equal(dApp.el('trace-body').children.length, 0);

  dApp.notice('Sticky error', 'error');
  for (let i = 0; i < 12; i++) dApp.notice(`Info ${i}`, 'info');
  assert.equal(dApp.run('notices.size'), 10);
  assert.equal(dApp.run('notices.has("Sticky error")'), true);
  assert.equal(dApp.el('notice').children.length, 10);
  for (let i = 0; i < 15; i++) dApp.notice(`Err ${i}`, 'error');
  assert.equal(dApp.run('notices.size'), 10);

  for (let i = 0; i < 25; i++) dApp.run(`setActivityCache("a${i}", {at: 1, events: []})`);
  assert.equal(dApp.run('activityCache.size'), 20);
  assert.equal(dApp.run('activityCache.has("a0")'), false);
  assert.equal(dApp.run('activityCache.has("a24")'), true);

  const cApp = loadApp(), cReqs = cApp.queue(), cRows = cApp.el('trace-rows');
  let tableTop = 0;
  cRows.getBoundingClientRect = () => ({top: tableTop, bottom: tableTop + 6000, height: 6000});
  cApp.window.innerHeight = 800;
  cApp.run('snapshot = {trace_storage_ok: true}; page = "traces";');
  for (let p = 0; p < 3; p++) {
    const reqP = cApp.loadTraces(p > 0);
    cReqs.shift().resolve(Array.from({length: 50}, (_, i) => ({trace_id: `t-${p}-${i}`, path: '/v1'})));
    await reqP;
  }
  assert.equal(cApp.run('traceItems.length'), 150);
  assert.ok(cRows.children.length <= 120);
  assert.equal(cRows.children[0].dataset.trace, 't-0-0');
  assert.equal(cRows.children.at(-1).dataset.spacer, 'true');
  tableTop = -5200;
  cApp.run('renderVirtualTable(traceVirtual, traceItems, traceRow, false)');
  assert.ok(cRows.children.length <= 120);
  assert.equal(cRows.children[0].dataset.spacer, 'true');
  assert.equal(cRows.children.at(-1).dataset.trace, 't-2-49');
  tableTop = 0;
  cApp.run('renderVirtualTable(traceVirtual, traceItems, traceRow, false)');
  assert.equal(cRows.children[0].dataset.trace, 't-0-0');
  cApp.renderPage = cApp.renderHeader = () => {};
  cApp.selectPage('pool');
  assert.equal(cApp.run('traceItems.length'), 0);
  assert.equal(cRows.children.length, 0);
});
