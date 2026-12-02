const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[2] || 'web/app.js', 'utf8');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.dataset = {}; this.attrs = {};
    this.style = {setProperty() {}}; this.handlers = {}; this.scrollTop = 0;
    this.classList = {
      add: name => this.classList.toggle(name, true), remove: name => this.classList.toggle(name, false),
      contains: name => (this.className || '').split(' ').includes(name),
      toggle: (name, force) => {
        const classes = new Set((this.className || '').split(' ').filter(Boolean));
        if (force ?? !classes.has(name)) classes.add(name); else classes.delete(name);
        this.className = [...classes].join(' ');
      },
    };
  }
  setAttribute(key, value) { this.attrs[key] = String(value); if (key === 'id') this.id = value; if (key === 'disabled') this.disabled = true; }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) {
    if (this.contains(document.activeElement) && document.activeElement !== this) document.activeElement = document.body;
    this.children = nodes;
  }
  set textContent(value) { this.children = [String(value)]; }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(''); }
  contains(node) { return node === this || this.children.some(child => child instanceof Element && child.contains(node)); }
  focus() { if (!this.disabled) document.activeElement = this; }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const match = node => selector === 'button' ? node.tagName === 'button'
      : selector.startsWith('.') ? selector.slice(1).split('.').every(name => (node.className || '').split(' ').includes(name))
      : selector.startsWith('#') ? node.id === selector.slice(1) : false;
    return this.children.flatMap(child => child instanceof Element ? [...(match(child) ? [child] : []), ...child.querySelectorAll(selector)] : []);
  }
}
const document = {
  body: new Element('body'), activeElement: null,
  createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  getElementById(id) { return this.body.querySelector(`#${id}`); },
  querySelectorAll(selector) { return this.body.querySelectorAll(selector); },
};
document.activeElement = document.body;
const root = id => { const node = new Element(); node.id = id; document.body.append(node); return node; };
for (const id of ['pool', 'inspector', 'issues-pop', 'health', 'window-seg', 'copy-endpoint', 'canvas', 'wires', 'wire-labels', 'devices']) root(id);
const requests = [];
const context = vm.createContext({document, Node: Element, URL, URLSearchParams, Date, Map, Set,
  setInterval() {}, setTimeout() {}, clearTimeout() {}, cancelAnimationFrame() {}, requestAnimationFrame() {},
  getComputedStyle: () => ({display:'none'}), navigator: {clipboard: {writeText: async () => {}}}, location: {hash: ''}, console});
vm.runInContext(source.split('const PAGES =')[0], context);
vm.runInContext(source.slice(source.indexOf('const poolWindowLoads ='), source.indexOf('element("health").addEventListener')), context);
vm.runInContext(source.slice(source.indexOf('let poolCopyTimer;'), source.indexOf('// Re-reads the status')), context);
vm.runInContext(`
  let page = 'pool';
  snapshot = {proxy_ok:true, trace_storage_ok:true, inference_url:'http://hub:8317', accounts:[
    {id:'work',provider:'codex',label:'Work',available:true,enabled:true,weight:1,capacity_known:true,models:[],
      quota:{Session:{used:100,reset:Date.now()/1000+3600}},resets:{available:2}},
    {id:'other',provider:'codex',label:'Other',available:true,resets:{available:1}}
  ]};
  selectedAccount = 'work';
  traffic['1h'] = {total:5,accounts:[],clients:[],edges:[]};
  activityCache.set('work',{at:Date.now(),events:[]});
  scheduleWires = () => {};
  notice = () => {};
  renderPage = () => renderInspector();
`, context);
context.request = route => new Promise((resolve, reject) => requests.push({route, resolve, reject}));
const drawWires = context.drawWires;
const run = code => vm.runInContext(code, context);
const element = id => document.getElementById(id);
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  run('renderInspector()');
  element('inspector').querySelector('.insp-b').scrollTop = 120;
  element('inspector').querySelector('button').focus();
  run('renderInspector()');
  assert.equal(element('inspector').querySelector('.insp-b').scrollTop, 120, 'Inspector preserves scroll on an action render');
  assert.equal(document.activeElement, element('close-inspector'), 'Inspector preserves close-button focus');

  await run('useReset(findAccount("work"))');
  assert.match(element('inspector-work-reset').textContent, /Confirm/);
  run('closeInspector(); openInspector("work")');
  assert.match(element('inspector-work-reset').textContent, /Use reset/, 'Closing disarms credit confirmation');
  await run('useReset(findAccount("work"))');
  let releaseInventory;
  context.settle = () => new Promise(resolve => { releaseInventory = resolve; });
  const reset = run('useReset(findAccount("work"))');
  assert.equal(requests.length, 1);
  await run('useReset(findAccount("work"))');
  assert.equal(requests.length, 1, 'Busy reset cannot submit twice');
  requests.shift().resolve({message:'Reset used.',available:1,settle:2});
  await flush();
  assert.equal(element('inspector-work-reset').disabled, true, 'Reset stays disabled through inventory settlement');
  run('openInspector("other")');
  assert.equal(element('inspector-other-reset').disabled, true, 'Another account explains the global reset lock');
  run('openInspector("work")');
  releaseInventory(); await reset;
  assert.notEqual(element('inspector-work-reset').disabled, true);
  requests.splice(0).forEach(item => item.resolve([])); await flush();

  run('activityCache.delete("work")');
  const activity = run('loadActivity("work")');
  await run('loadActivity("work")');
  assert.equal(requests.length, 1, 'Activity reads deduplicate');
  requests.shift().reject(new Error('offline')); await activity;
  assert.match(element('inspector-activity').textContent, /Could not load/);
  const retry = element('inspector-retry-activity').handlers.click();
  assert.match(element('inspector-activity').textContent, /Loading/);
  requests.shift().resolve([]); await retry;
  assert.match(element('inspector-activity').textContent, /None in the recent log/);

  context.settle = async () => {};
  context.refresh = async () => {};
  run('openInspector("other")');
  assert.equal(element('inspector-other-pause').textContent, 'Pause');
  const pausing = run('togglePause("other")');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].route, '/api/accounts/other/pause');
  assert.equal(run('accountState(findAccount("other"))'), 'paused', 'Pause shows before the hub answers');
  assert.equal(element('inspector-other-pause').disabled, true, 'Pause cannot submit twice');
  await run('togglePause("other")'); assert.equal(requests.length, 1);
  requests.shift().resolve({id:'other', paused:true, settle:3}); await pausing;
  assert.equal(element('inspector-other-pause').textContent, 'Resume');
  assert.match(element('inspector').textContent, /Never takes requests/);
  assert.equal(element('inspector-other-reset'), null, 'A paused account offers no banked reset');
  run('findAccount("other").requires_sign_in = true');
  assert.equal(run('accountState(findAccount("other"))'), 'paused', 'Paused wins over sign-in');
  assert.equal(run('pool("codex").signin.length'), 0, 'A paused account does not count as needing sign-in');
  assert.equal(run('issues().some(item => /needs sign-in/.test(item.title))'), false);
  assert.equal(run('pool("codex").paused.length'), 1);
  assert.equal(run('pool("codex").regular.map(account => account.id).join()'), 'work');
  run('findAccount("other").requires_sign_in = false');
  const resuming = run('togglePause("other")');
  assert.equal(run('accountState(findAccount("other"))'), 'ready');
  requests.shift().reject(new Error('The proxy could not apply this action.')); await resuming;
  assert.equal(run('accountState(findAccount("other"))'), 'paused', 'A failed resume puts the account back to paused');
  run('findAccount("work").enabled = false');
  const outage = run('issues().find(item => item.title === "Codex is down.")');
  assert.match(outage.text, /All 2 of its accounts are paused/);
  run('findAccount("work").requires_sign_in = true');
  assert.equal(run('issues().find(item => item.title === "Codex is down.").action.label'), 'Inspect', 'A paused pool offers Inspect, not sign-in');
  run('findAccount("work").requires_sign_in = false');
  run('findAccount("work").enabled = true; findAccount("other").enabled = true; openInspector("work")');

  context.renderPage = () => { context.renderedWindow = run('routingWindow'); context.renderedTraffic = run('currentTraffic()'); };
  const switchWindow = value => element('window-seg').handlers.click({target:{closest:()=>({dataset:{window:value}})}});
  await switchWindow('24h');
  assert.equal(context.renderedWindow, '24h');
  assert.equal(context.renderedTraffic, null, 'Window switch clears old totals immediately');
  assert.equal(run('poolWindowLoads.has("24h")'), true);
  await switchWindow('24h'); assert.equal(requests.length, 1, 'Loading window cannot submit twice');
  await switchWindow('1h');
  requests.shift().reject(new Error('offline')); await flush();
  assert.equal(run('routingFailed'), false, 'Old window failure does not poison the selected window');
  await switchWindow('24h'); requests.shift().reject(new Error('offline')); await flush();
  assert.equal(run('routingFailed'), true);
  await switchWindow('24h'); requests.shift().resolve({total:24,accounts:[],clients:[]}); await flush();
  assert.equal(context.renderedTraffic.total, 24, 'Selected failed window can retry');

  let finishCopy; const copies = [];
  context.navigator.clipboard.writeText = value => { copies.push(value); return new Promise(resolve => { finishCopy = resolve; }); };
  const copying = element('copy-endpoint').handlers.click();
  await element('copy-endpoint').handlers.click();
  assert.equal(copies.length, 1);
  assert.equal(element('copy-endpoint').getAttribute('aria-busy'), 'true');
  finishCopy(); await copying;
  assert.equal(element('copy-endpoint').getAttribute('aria-label'), 'Inference endpoint copied');
  const card = new Element(); card.className = 'dev';
  const client = new Element(); client.className = 'cli'; client.dataset.client = 'client';
  card.append(client); element('devices').append(card);
  run('traffic[routingWindow].edges = [{account:"work",client:"client"}]; selectedAccount="work"');
  drawWires();
  assert.equal(client.classList.contains('hl'), true, 'Selection highlights clients when wires are hidden');
  run('selectedAccount = null'); drawWires();
  assert.equal(client.classList.contains('hl'), false, 'Mobile selection clears immediately');
  assert.equal(element('devices').classList.contains('dim'), false);
  run(`snapshot.accounts.push({id:'cl',provider:'claude',label:'Claude',available:true,enabled:true,models:[],
    quota:{Session:{used:10},Weekly:{used:20},Fable:{used:100,reset:Date.now()/1000+86400}}})`);
  assert.equal(run('accountState(findAccount("cl"))'), 'ready', 'A spent Fable limit does not put the account at its limit');
  assert.deepEqual([...run('quotaWindows(findAccount("cl")).map(window => window.name)')], ['Session', 'Weekly', 'Fable']);
  run('renderPage = () => {}');
  assert.match(run('accountNode(findAccount("cl")).getAttribute("aria-label")'), /Fable 0% left/, 'The account node shows the Fable meter');
  assert.equal(run('accountNode(findAccount("cl")).querySelector(".mms").children.length'), 3, 'Three quota columns with Fable shown');
  const foot = () => run('fableControl()');
  assert.equal(foot().querySelector('.switch').getAttribute('aria-checked'), 'true', 'Fable shows by default');
  const hiding = foot().querySelector('.switch').handlers.click();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].route, '/api/display');
  assert.equal(run('fableShown()'), false, 'The switch flips before the hub answers');
  assert.doesNotMatch(run('accountNode(findAccount("cl")).getAttribute("aria-label")'), /Fable/, 'Hidden from the account node');
  assert.equal(run('accountNode(findAccount("cl")).querySelector(".mms").children.length'), 2, 'The Fable column leaves the diagram');
  assert.equal(run('pool("claude").windows.some(window => window.name === "Fable")'), false, 'Hidden from the pool summary');
  await run('setFable(true)'); assert.equal(requests.length, 1, 'A pending switch cannot submit twice');
  requests.shift().resolve({show_fable:false}); await hiding;
  assert.equal(run('snapshot.display.show_fable'), false);
  const showing = run('setFable(true)');
  requests.shift().reject(new Error('The proxy could not apply this action.')); await showing;
  assert.equal(run('fableShown()'), false, 'A failed change puts the switch back');
  run('snapshot.display = undefined');
  assert.equal(run('fableShown()'), true, 'A hub without the setting shows Fable');
  context.getComputedStyle = () => ({display:'block'});
  for (const id of ['hub', 'route-claude', 'account-cl']) root(id);
  for (const id of ['canvas', 'hub', 'route-claude', 'account-cl']) {
    element(id).getBoundingClientRect = () => ({left:0, right:100, top:0, bottom:40, width:100, height:40});
  }
  const weeklyReset = new Date();
  weeklyReset.setDate(weeklyReset.getDate() + 4);
  weeklyReset.setHours(20, 0, 0, 0);
  run(`findAccount("cl").quota.Weekly = {used:100, reset:${weeklyReset.getTime() / 1000}}`);
  drawWires();
  const weekday = weeklyReset.toLocaleDateString([], {weekday:'short'});
  const time = weeklyReset.toLocaleTimeString([], {hour:'numeric', minute:'2-digit'});
  const spaced = text => text.replace(/\s/g, ' ');
  assert.ok(spaced(run('accountNode(findAccount("cl")).textContent')).includes(`At limitback ${spaced(`${weekday} ${time}`)}`),
    'The account node names the day a weekly-limited account returns');

  run(`snapshot.accounts.push({id:'ai',provider:'claude',label:'ai',available:true,enabled:true,models:[],
    quota:{Session:{used:0},Weekly:{used:100},Fable:{used:96}},resets:{available:0},
    fable_resets:{available:2,next_expiry:'2027-03-09T07:59:00+00:00',clears_session:true}},
    {id:'main',provider:'claude',label:'Main',available:true,enabled:true,models:[],
    quota:{Weekly:{used:34},Fable:{used:0}},resets:{available:0},
    fable_resets:{available:2,next_expiry:'2027-03-09T07:59:00+00:00',clears_session:false}})`);
  requests.splice(0);
  run('activityCache.set("ai", {at: Date.now(), events: []}); activityCache.set("main", {at: Date.now(), events: []})');
  context.request = (route, body) => new Promise((resolve, reject) => requests.push({route, body, resolve, reject}));
  run('selectedAccount = "ai"; renderPage = () => renderInspector(); renderInspector()');
  assert.equal(element('inspector-ai-reset'), null, 'A Fable reset is not offered as a regular reset');
  assert.match(element('inspector-ai-fable-reset').textContent, /Use Fable reset \(2\)/);
  assert.match(element('inspector').textContent, /refills Fable \(96% used\) and returns what Fable used to the week/);
  assert.match(run('accountNode(findAccount("ai")).textContent'), /Reset available/, 'An account at its limit says a reset would bring it back');
  assert.match(run('accountNode(findAccount("ai")).getAttribute("aria-label")'), /2 Fable resets available/, 'Screen readers hear how many');
  await run('useReset(findAccount("ai"), "fable")');
  assert.equal(requests.length, 0, 'The first click only arms the Fable reset');
  assert.match(element('inspector-ai-fable-reset').textContent, /Confirm: use 1 of 2 Fable resets/);
  const fableReset = run('useReset(findAccount("ai"), "fable")');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].route, '/api/accounts/ai/reset');
  assert.equal(JSON.stringify(requests[0].body), '{"kind":"fable"}', 'The hub is told to spend a Fable reset');
  requests.shift().resolve({message:'Done.', kind:'fable', available:1, settle:4}); await fableReset;
  run('selectedAccount = "main"; renderInspector()');
  assert.equal(element('inspector-main-fable-reset').disabled, true, 'Nothing to refill keeps the Fable reset');
  assert.match(element('inspector-main-fable-reset').textContent, /nothing to refill/);
  console.log('Pool interactions passed scroll, focus, reset settlement, confirmation, activity retry, window races, copy feedback, pause and resume, the Fable switch, the weekday on limit labels, Fable resets, and mobile selection');
})().catch(error => { console.error(error); process.exitCode = 1; });
