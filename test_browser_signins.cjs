const assert = require('node:assert/strict');
const {loadApp, runTest} = require('./browser_harness.cjs');

const app = loadApp(), {el, run} = app, reqs = app.queue(), notices = [];
app.notice = m => notices.push(m);
app.renderSignins = () => assert.fail('unexpected renderSignins');
run('snapshot = {accounts: [{id:"work",label:"Work",provider:"codex",requires_sign_in:true}]}; page = "pool";');
const batch = (event = 'completed', n = 50, before = 200) => Array.from({length: n}, (_, i) => ({
  id: before - i, account_id: 'work', provider: 'codex', label: 'Work', source: 'web',
  action: event === 'token_refreshed' ? 'observation' : 'reauth', event, occurred_at: 1000 - i,
}));
const load = async (append, res) => {
  const p = app.loadHistory(append), r = reqs.shift();
  res instanceof Error ? r.reject(res) : r.resolve(res);
  await p; return r.route;
};

runTest(async () => {
  // Stable filter chips
  app.renderHistoryChips(); const chips = [...el('history-chips').children];
  run('historyQuery="work"; historyTokens=true'); app.renderHistoryChips();
  assert.equal(el('history-chips').children[0], chips[0]);
  assert.equal(chips[1].getAttribute('aria-pressed'), 'true');
  assert.equal(chips.at(-1).getAttribute('aria-pressed'), 'true');

  // Coalescing, stable rows across unchanged & hidden-token refreshes
  run('historyQuery=""; historyTokens=false');
  const first = app.loadHistory(false);
  assert.equal(el('history-more').getAttribute('aria-busy'), 'true');
  assert.equal(app.loadHistory(false), first);
  reqs.shift().resolve(batch()); await first;
  const rows = el('history-rows'), firstRow = rows.children[0];
  assert.equal(rows.children.length, 50);
  await load(false, batch()); assert.equal(rows.children[0], firstRow);
  await load(false, [...batch('token_refreshed', 1, 201), ...batch()]); assert.equal(rows.children[0], firstRow);

  // Pagination coalescing, cursor, failure preserves existing rows
  const earlier = app.loadHistory(true); assert.equal(app.loadHistory(true), earlier);
  const er = reqs.shift(); assert.match(er.route, /before=151/);
  er.resolve(batch('completed', 50, 151)); await earlier;
  assert.equal(rows.children.length, 99); assert.equal(run('historyPaged'), true);
  await load(true, new Error('Offline'));
  assert.equal(run('historyPaged'), true); assert.equal(el('history-more').disabled, false);
  assert.equal(rows.children.length, 99);

  // Stale filter rejection does not overwrite current results
  run('historyQuery="work"'); const stale = app.loadHistory(false), staleReq = reqs.shift();
  run('historyQuery=""; historyTokens=true'); await load(false, batch('completed', 1));
  staleReq.reject(new Error('Stale failure')); await stale;
  assert.doesNotMatch(notices.at(-1), /Stale/); assert.equal(rows.children.length, 1);

  // Filtered empty page clears when earlier visible rows load; failed filter resets before=0
  run('historyTokens=false');
  await load(false, batch('token_refreshed')); assert.equal(rows.children[0].dataset.empty, 'true');
  await load(true, batch('completed', 2, 150));
  assert.equal(rows.querySelectorAll('tr[data-event]').length, 2);
  assert.equal(el('history-status').textContent, '2 events shown.');
  run('historyQuery="work"'); await load(false, new Error('Offline'));
  assert.match(await load(true, []), /before=0/);
  assert.equal(rows.children.length, 1); assert.equal(rows.children[0].dataset.empty, 'true');

  // Timeline coalescing & sign-out cause formatting
  const tl = app.loadTimeline(true); assert.equal(app.loadTimeline(true), tl);
  reqs.shift().resolve([]); await tl;
  assert.equal(el('timeline').getAttribute('aria-busy'), null);
  const so = {event: 'sign_in_required', provider: 'codex', occurred_at: 100000, detail: {
    code: 'refresh_token_invalidated', message: 'Your session has ended. Please log in again.',
    last_good_request_at: 99998, signed_in_at: 100000 - 6 * 3600, last_refresh_at: 100000 - 3600}};
  assert.deepEqual([...app.signOutLines(so)].map(s => s.replace(/\u00a0/g, ' ')), [
    'OpenAI: “Your session has ended. Please log in again.” (refresh_token_invalidated)',
    'Last good request 2 s before · 6 h after sign-in · 1 h after token renewal']);
  assert.deepEqual([...app.signOutLines({...so, detail: null})], []);
  assert.deepEqual([...app.signOutLines({...so, event: 'completed'})], []);

  // Windowed history pagination past 120 rows keeps full historyItems & accurate count while bounding DOM <= 120
  run('page = "signins"; historyQuery = ""; historyTokens = false; historyView.rowsKey = ""; historyView.loadedQuery = "";');
  await load(false, batch('completed', 50, 500));
  await load(true, batch('completed', 50, 450));
  await load(true, batch('completed', 50, 400));
  assert.equal(run('historyItems.length'), 150);
  assert.equal(run('historyView.ids.size'), 150);
  assert.ok(rows.children.length <= 120);
  assert.match(el('history-status').textContent, /^150 events shown/);
  app.renderPage = app.renderHeader = () => {};
  app.selectPage('pool');
  assert.equal(run('historyItems.length'), 0);
  assert.equal(run('historyView.ids.size'), 0);
  assert.equal(rows.children.length, 0);
});
