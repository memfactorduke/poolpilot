const assert = require('node:assert/strict');
const {loadApp, flush, runTest} = require('./browser_harness.cjs');

const app = loadApp({autoCreate: false});
for (const id of ['pool', 'inspector', 'issues-pop', 'wires', 'wire-labels', 'devices']) app.el(id);
const reqs = app.queue(), {document, run, Element} = app;
const el = id => document.getElementById(id), stateOf = id => run(`accountState(findAccount("${id}"))`);
run(`
  page = 'pool'; selectedAccount = 'work';
  snapshot = {proxy_ok:true, accounts:[
    {id:'work',provider:'codex',label:'Work',available:true,enabled:true,models:[],
      quota:{Session:{used:100,reset:Date.now()/1000+3600}},resets:{available:2}},
    {id:'other',provider:'codex',label:'Other',available:true,resets:{available:1}}
  ]};
  traffic['1h'] = {total:5,accounts:[],clients:[],edges:[]};
  activityCache.set('work',{at:Date.now(),events:[]});
  const origScheduleWires = scheduleWires;
  scheduleWires = notice = () => {}; renderPage = () => renderInspector();
`);

runTest(async () => {
  // Banked reset: arm, disarm on close, double-submit guard, settlement lock across accounts
  await run('useReset(findAccount("work"))');
  assert.match(el('inspector-work-reset').textContent, /Confirm/);
  run('closeInspector(); openInspector("work")');
  assert.match(el('inspector-work-reset').textContent, /Use reset/);
  await run('useReset(findAccount("work"))');
  let release; app.settle = () => new Promise(r => { release = r; });
  const reset = run('useReset(findAccount("work"))');
  await run('useReset(findAccount("work"))'); assert.equal(reqs.length, 1);
  reqs.shift().resolve({message:'Reset used.',available:1,settle:2}); await flush();
  assert.equal(el('inspector-work-reset').disabled, true);
  run('openInspector("other")'); assert.equal(el('inspector-other-reset').disabled, true);
  run('openInspector("work")'); release(); await reset;
  assert.equal(el('inspector-work-reset').disabled, false);
  reqs.splice(0).forEach(r => r.resolve([])); await flush();

  // Activity: deduplicate, error state, retry
  run('activityCache.delete("work")');
  const activity = run('loadActivity("work")');
  await run('loadActivity("work")'); assert.equal(reqs.length, 1);
  reqs.shift().reject(new Error('offline')); await activity;
  assert.match(el('inspector-activity').textContent, /Could not load/);
  const retry = el('inspector-retry-activity').handlers.click();
  assert.match(el('inspector-activity').textContent, /Loading/);
  reqs.shift().resolve([]); await retry;
  assert.match(el('inspector-activity').textContent, /None in the recent log/);

  // Pause/resume: optimistic state, double-submit guard, rollback, issues precedence
  app.settle = app.refresh = async () => {};
  run('openInspector("other")');
  const pausing = run('togglePause("other")');
  assert.equal(reqs.length, 1); assert.equal(reqs[0].route, '/api/accounts/other/pause');
  assert.equal(stateOf('other'), 'paused'); assert.equal(el('inspector-other-pause').disabled, true);
  await run('togglePause("other")'); assert.equal(reqs.length, 1);
  reqs.shift().resolve({id:'other', paused:true, settle:3}); await pausing;
  assert.equal(el('inspector-other-pause').textContent, 'Resume');
  assert.match(el('inspector').textContent, /Never takes requests/);
  assert.equal(el('inspector-other-reset'), null);
  run('findAccount("other").requires_sign_in = true');
  assert.equal(stateOf('other'), 'paused'); assert.equal(run('pool("codex").signin.length'), 0);
  assert.equal(run('issues().some(i => /needs sign-in/.test(i.title))'), false);
  assert.equal(run('pool("codex").paused.length'), 1);
  assert.equal(run('pool("codex").regular.map(a => a.id).join()'), 'work');
  run('findAccount("other").requires_sign_in = false');
  const resuming = run('togglePause("other")'); assert.equal(stateOf('other'), 'ready');
  reqs.shift().reject(new Error('failed')); await resuming;
  assert.equal(stateOf('other'), 'paused');
  run('findAccount("work").enabled = false');
  assert.match(run('issues().find(i => i.title === "Codex is down.").text'), /All 2 of its accounts are paused/);
  run('findAccount("work").requires_sign_in = true');
  assert.equal(run('issues().find(i => i.title === "Codex is down.").action.label'), 'Inspect');
  run('findAccount("work").requires_sign_in = false; findAccount("work").enabled = findAccount("other").enabled = true; openInspector("work")');

  // Window switch: immediate clear, dedup, stale error isolation, retry
  app.renderPage = () => { app.rw = run('routingWindow'); app.rt = run('currentTraffic()'); };
  const sw = v => el('window-seg').handlers.click({target:{closest:()=>({dataset:{window:v}})}});
  await sw('24h');
  assert.equal(app.rw, '24h'); assert.equal(app.rt, null); assert.equal(run('poolWindowLoads.has("24h")'), true);
  await sw('24h'); assert.equal(reqs.length, 1);
  await sw('1h'); reqs.shift().reject(new Error('offline')); await flush();
  assert.equal(run('routingFailed'), false);
  await sw('24h'); reqs.shift().reject(new Error('offline')); await flush();
  assert.equal(run('routingFailed'), true);
  await sw('24h'); reqs.shift().resolve({total:24,accounts:[],clients:[]}); await flush();
  assert.equal(app.rt.total, 24);
  // Switching back to 1h uses the cached window immediately with zero extra network request.
  await sw('1h');
  assert.equal(reqs.length, 0);
  assert.equal(app.rt.total, 5);
  await sw('24h');
  assert.equal(reqs.length, 0);
  assert.equal(app.rt.total, 24);

  // Mobile wire highlight
  const card = new Element(), client = new Element();
  card.className = 'dev'; client.className = 'cli'; client.dataset.client = 'client';
  card.append(client); el('devices').append(card);
  run('traffic[routingWindow].edges = [{account:"work",client:"client"}]; selectedAccount="work"');
  app.drawWires(); assert.equal(client.classList.contains('hl'), true);
  run('selectedAccount = null'); app.drawWires();
  assert.equal(client.classList.contains('hl'), false); assert.equal(el('devices').classList.contains('dim'), false);

  // Fable quota, display switch (double-submit guard & rollback), weekly limit label
  run(`snapshot.accounts.push({id:'cl',provider:'claude',label:'Claude',available:true,enabled:true,models:[],
    quota:{Session:{used:10},Weekly:{used:20},Fable:{used:100,reset:Date.now()/1000+86400}}}); renderPage = () => {}`);
  const clNode = () => run('accountNode(findAccount("cl"))');
  assert.equal(stateOf('cl'), 'ready');
  assert.deepEqual([...run('quotaWindows(findAccount("cl")).map(w => w.name)')], ['Session', 'Weekly', 'Fable']);
  assert.match(clNode().getAttribute('aria-label'), /Fable 0% left/);
  assert.equal(clNode().querySelector('.mms').children.length, 3);
  assert.equal(run('fableControl().querySelector(".switch").getAttribute("aria-checked")'), 'true');
  const hiding = run('fableControl().querySelector(".switch")').handlers.click();
  assert.equal(reqs.length, 1); assert.equal(reqs[0].route, '/api/display');
  assert.equal(run('fableShown()'), false);
  assert.doesNotMatch(clNode().getAttribute('aria-label'), /Fable/);
  assert.equal(clNode().querySelector('.mms').children.length, 2);
  assert.equal(run('pool("claude").windows.some(w => w.name === "Fable")'), false);
  await run('setFable(true)'); assert.equal(reqs.length, 1);
  reqs.shift().resolve({show_fable:false}); await hiding;
  const showing = run('setFable(true)'); reqs.shift().reject(new Error('failed')); await showing;
  assert.equal(run('fableShown()'), false);
  run('snapshot.display = undefined'); assert.equal(run('fableShown()'), true);
  app.getComputedStyle = () => ({display:'block'});
  for (const id of ['canvas', 'hub', 'route-claude', 'account-cl']) app.el(id).getBoundingClientRect = () => ({left:0, right:100, top:0, bottom:40});
  const wr = new Date(); wr.setDate(wr.getDate() + 4); wr.setHours(20, 0, 0, 0);
  run(`findAccount("cl").quota.Weekly = {used:100, reset:${wr.getTime() / 1000}}`);
  app.drawWires();
  const sp = s => s.replace(/\s/g, ' ');
  assert.ok(sp(clNode().textContent).includes(`At limitback ${sp(`${wr.toLocaleDateString([], {weekday:'short'})} ${wr.toLocaleTimeString([], {hour:'numeric', minute:'2-digit'})}`)}`));

  // Fable resets: separate from standard reset, arm/confirm, payload kind, nothing-to-refill lock
  run(`snapshot.accounts.push(
    {id:'ai',provider:'claude',label:'ai',available:true,enabled:true,models:[],quota:{Session:{used:0},Weekly:{used:100},Fable:{used:96}},resets:{available:0},fable_resets:{available:2,next_expiry:'2027-03-09T07:59:00+00:00',clears_session:true}},
    {id:'main',provider:'claude',label:'Main',available:true,enabled:true,models:[],quota:{Weekly:{used:34},Fable:{used:0}},resets:{available:0},fable_resets:{available:2,clears_session:false}});
    activityCache.set("ai",{at:Date.now(),events:[]}); activityCache.set("main",{at:Date.now(),events:[]});
    selectedAccount="ai"; renderPage=()=>renderInspector(); renderInspector()`);
  reqs.splice(0);
  assert.equal(el('inspector-ai-reset'), null);
  assert.match(el('inspector-ai-fable-reset').textContent, /Use Fable reset \(2\)/);
  assert.match(el('inspector').textContent, /refills Fable \(96% used\) and returns what Fable used to the week/);
  assert.match(run('accountNode(findAccount("ai")).textContent'), /Reset available/);
  assert.match(run('accountNode(findAccount("ai")).getAttribute("aria-label")'), /2 Fable resets available/);
  await run('useReset(findAccount("ai"), "fable")'); assert.equal(reqs.length, 0);
  assert.match(el('inspector-ai-fable-reset').textContent, /Confirm: use 1 of 2 Fable resets/);
  const fableReset = run('useReset(findAccount("ai"), "fable")');
  assert.equal(reqs.length, 1); assert.equal(reqs[0].route, '/api/accounts/ai/reset');
  assert.equal(JSON.stringify(reqs[0].body), '{"kind":"fable"}');
  reqs.shift().resolve({message:'Done.', kind:'fable', available:1, settle:4}); await fableReset;
  run('selectedAccount = "main"; renderInspector()');
  assert.equal(el('inspector-main-fable-reset').disabled, true);
  assert.match(el('inspector-main-fable-reset').textContent, /nothing to refill/);

  // A reserve held out on purpose gives the hub's reason, raises no issue and isn't told to sign in
  run(`snapshot.accounts.push({id:'res',provider:'claude',label:'Res',reserve:true,available:false,enabled:true,models:[],status:'Held out',
      quota:{Session:{used:100},Weekly:{used:24}},drain:{note:'Held out · reserve keeps 75% of its week, 76% left · back in 3d 17h'}});
    activityCache.set("res",{at:Date.now(),events:[]}); selectedAccount = "res"; renderInspector()`);
  assert.match(run('accountNode(findAccount("res")).textContent'), /Held outreserve keeps 75% of its week, 76% left/);
  assert.equal(run('issues().some(i => i.text.includes("Res"))'), false);
  assert.equal(el('inspector').querySelector('.primary'), null);

  // Sticky wire scroll optimization tracks both #hub and #devices so right-hand wires never detach
  let devsTop = 20, draws = 0;
  app.el('canvas').getBoundingClientRect = () => ({left: 0, right: 800, top: 0, bottom: 600, width: 800, height: 600});
  app.el('hub').getBoundingClientRect = () => ({left: 300, right: 500, top: 20, bottom: 220});
  app.el('devices').getBoundingClientRect = () => ({left: 600, right: 780, top: devsTop, bottom: devsTop + 120});
  const realDraw = app.drawWires;
  app.drawWires();
  app.drawWires = () => { draws++; realDraw(); };
  app.run('scheduleWires = origScheduleWires;');
  // Unchanged hub and devices skips redraw on scrollOnly=true
  app.run('scheduleWires(true)');
  for (const [id, cb] of [...app.frames.entries()]) { app.frames.delete(id); cb(); }
  assert.equal(draws, 0);
  // Moving only #devices (hub stopped at bottom of sticky range) triggers redraw
  devsTop = 60;
  app.run('scheduleWires(true)');
  for (const [id, cb] of [...app.frames.entries()]) { app.frames.delete(id); cb(); }
  assert.equal(draws, 1);
});
