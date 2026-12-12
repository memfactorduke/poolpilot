const assert = require('node:assert/strict');
const {loadApp, flush, runTest} = require('./browser_harness.cjs');

const app = loadApp(), {el, run} = app, calls = [], reqs = [], notices = [];
for (const s of ['open', 'provider', 'verify']) el('signin-step-' + s).append(new app.Element('span'));
app.notice = m => notices.push(m); app.refresh = app.catchUp = () => {};
app.request = route => (calls.push(route), new Promise((res, rej) => reqs.push(v => v instanceof Error ? rej(v) : res(v))));
const ev = () => ({preventDefault() { this.prevented = true; }});
const acct = {id: 'account', provider: 'codex', label: 'Work'};
const sess = id => ({id, provider: 'codex', label: 'Work', expires_at: Date.now() / 1000 + 290, url: 'https://example.invalid/signin'});
const close = () => { el('signin').open = false; return el('signin').handlers.close(); };
const open = async id => { const p = app.openSignIn(acct); await flush(); reqs.shift()(sess(id)); await p; };
const poll = async res => { const p = app.pollSignIn(); reqs.shift()(res); await p; };
const submit = () => el('signin-form').handlers.submit(ev());

runTest(async () => {
  // Closing during preparation cancels before retry; stale poll cannot hijack reopened session
  const starting = app.openSignIn(acct); await flush();
  assert.equal(el('signin').dataset.stage, 'preparing');
  const resolveStart = reqs.shift(); await close();
  const reopening = app.openSignIn(acct);
  resolveStart(sess('old')); await flush();
  assert.equal(calls.at(-1), '/api/reauth/old/cancel');
  reqs.shift()({status: 'cancelled'}); await starting; await flush();
  assert.equal(calls.at(-1), '/api/accounts/account/reauth');
  reqs.shift()(sess('new')); await reopening;
  assert.ok(el('signin-native').href.includes('session=new'));

  const oldPoll = app.pollSignIn(), resolveOld = reqs.shift(), closing = close(); await flush();
  assert.equal(calls.at(-1), '/api/reauth/new/cancel'); assert.equal(el('signin-link').href, undefined);
  const reopenAgain = app.openSignIn(acct);
  reqs.shift()({status: 'cancelled'}); await closing; await flush();
  reqs.shift()(sess('latest')); await reopenAgain;
  resolveOld({status: 'ok'}); await oldPoll;
  assert.equal(run('signInSession.id'), 'latest');
  await poll({status: 'wait', native_attached: true}); assert.equal(el('signin').dataset.stage, 'waiting');
  await poll({status: 'ok', label: 'Work'});
  assert.equal(el('signin').dataset.stage, 'complete'); assert.equal(run('signInSession'), null);
  await open('lost'); await poll(Object.assign(new Error('Not found'), {status: 404}));
  assert.equal(run('signInSession'), null); assert.equal(el('signin').dataset.stage, 'error');
  assert.equal(el('signin-retry').hidden, false);

  // Busy helper port or silent helper reveals browser path; duplicate add & wrong-account rejection
  await open('helper');
  el('signin-manual').hidden = true; el('signin-native').handlers.click();
  await poll({status: 'wait', native_error: 'port_busy', expires_in: 120});
  assert.equal(el('signin-manual').hidden, false); assert.match(el('signin-state').textContent, /port is in use/);
  el('signin-manual').hidden = true; el('signin-native').handlers.click();
  run('signInSession.nativeOpenedAt = Date.now() - 7000');
  await poll({status: 'wait', expires_in: 110});
  assert.equal(el('signin-manual').hidden, false); assert.match(el('signin-state').textContent, /did not open/);
  await poll({status: 'ok', duplicate: true, label: 'Work'});
  assert.match(el('signin-state').textContent, /already in the pool as Work/);
  await open('wrong'); await poll({status: 'error', reason: 'wrong_account'});
  assert.match(el('signin-state').textContent, /different account or workspace/);

  // Duplicate open blocked; callback validation, submit/close lock, stale poll during submit
  const cbFlow = app.openSignIn(acct); await flush();
  const n0 = calls.length, dupOpen = app.openSignIn(acct);
  reqs.shift()(sess('callback')); await cbFlow; await flush();
  assert.equal(calls.length, n0); await dupOpen;
  app.startBrowserSignIn();
  const n1 = calls.length; await submit();
  assert.equal(calls.length, n1); assert.match(el('signin-callback').validationMessage, /full localhost address/);
  el('signin-callback').value = 'http://localhost:1455/auth/callback?code=test&state=test';
  el('signin-callback').handlers.input();
  const pendingPoll = app.pollSignIn(), resolvePending = reqs.shift(), submitting = submit();
  assert.equal(el('signin-submit').getAttribute('aria-busy'), 'true');
  assert.equal(el('signin-close').disabled, true); assert.equal(el('signin').dataset.stage, 'verifying');
  const ce = ev(); el('signin').handlers.cancel(ce); assert.equal(ce.prevented, true);
  const n2 = calls.length; await submit(); assert.equal(calls.length, n2);
  resolvePending({status: 'ok', label: 'Work'}); await pendingPoll;
  assert.equal(run('signInSession.id'), 'callback'); assert.equal(el('signin-close').disabled, true);
  reqs.shift()(new Error('Callback did not match')); await submitting;
  assert.equal(el('signin-close').disabled, false);
  assert.match(el('signin-state').textContent, /Callback did not match/);

  // Countdown tick, accepted callback ignores stale wait, close after callback doesn't cancel
  const slowPoll = app.pollSignIn(), resolveSlow = reqs.shift();
  run('signInSession.deadline = Date.now()/1000 + 61'); app.tick();
  assert.match(el('signin-expiry').textContent.replace(/\u00a0/g, ' '), /1 min 1 s left/);
  const accepted = submit(); reqs.shift()({status: 'wait', callback_received: true}); await accepted;
  assert.equal(el('signin-close').disabled, false); assert.equal(el('signin-manual').hidden, true);
  resolveSlow({status: 'wait', callback_received: false}); await slowPoll;
  assert.equal(run('signInSession.callbackReceived'), true); assert.equal(el('signin').dataset.stage, 'verifying');
  const cancels = calls.filter(r => r.endsWith('/cancel')).length;
  await close(); assert.equal(calls.filter(r => r.endsWith('/cancel')).length, cancels);
  assert.match(notices.at(-1), /finishing/);

  // Transient poll failure shows retry notice and recovers
  await open('recovery'); app.startBrowserSignIn();
  await poll(new Error('Network unavailable'));
  assert.match(el('signin-state').textContent, /Retrying automatically/);
  await poll({status: 'wait', native_attached: true});
  assert.match(el('signin-state').textContent, /paste it here/);
  assert.equal(el('signin-manual').hidden, false);
  assert.doesNotMatch(el('signin-state').textContent, /Retrying automatically/);
});
