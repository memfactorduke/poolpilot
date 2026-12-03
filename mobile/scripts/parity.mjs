// Checks that the app's account model (src/lib/model.ts) reads a hub status exactly as the web dashboard
// (web/app.js) does: account states, quota windows, pool weighting, Fable refills and the issue list.
//
//   node scripts/parity.mjs [status.json ...]
//
// With no arguments it checks the mock hub's starting accounts. Pass saved /api/status replies to check real ones.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

import * as app from '../src/lib/model.ts';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, '../../web/app.js'), 'utf8');

function webModel(snapshot) {
  const context = vm.createContext({
    document: { getElementById: () => null }, URL, URLSearchParams, Date, Map, Set, Math, Number, String, Object, Array, JSON, RegExp,
    setInterval() {}, setTimeout() {}, clearTimeout() {}, console, location: { hash: '' }, globalThis: {},
  });
  vm.runInContext(source.slice(0, source.indexOf('function renderHeader()')), context);
  vm.runInContext(source.slice(source.indexOf('function bankedResets('), source.indexOf('function fableEffect(')), context);
  vm.runInContext(source.slice(source.indexOf('function ultrafastDelivered('), source.indexOf('function speedPill(')), context);
  vm.runInContext('var fallbackOn = () => snapshot?.speed_policy?.ultrafast_fallback !== false;', context);
  context.__snapshot = snapshot;
  vm.runInContext('snapshot = __snapshot;', context);
  return context;
}

function mockSnapshot() {
  const script = `import json, sys; sys.path.insert(0, ${JSON.stringify(path.join(here, '../mock-hub'))}); import server; print(json.dumps(server.starting_state()["snapshot"]))`;
  return JSON.parse(execFileSync('python3', ['-c', script], { encoding: 'utf8' }));
}

const plain = (value) => JSON.parse(JSON.stringify(value, (key, item) => (item instanceof Date ? item.toISOString() : item)));

function check(name, snapshot) {
  for (const showFable of [true, false]) {
    snapshot.display = { show_fable: showFable };
    const web = webModel(snapshot);
    const run = (code) => plain(vm.runInContext(code, web));
    for (const account of snapshot.accounts) {
      web.__account = account;
      assert.equal(app.accountState(account, showFable), run('accountState(__account)'), `${name}: state of ${account.label}`);
      assert.deepEqual(plain(app.quotaWindows(account, showFable)), run('quotaWindows(__account)'), `${name}: windows of ${account.label}`);
      assert.deepEqual(app.fableRefills(account), run('fableRefills(__account)'), `${name}: Fable refills of ${account.label}`);
      assert.equal(app.failureCause(account, showFable), run('failureCause(__account)'), `${name}: failure cause of ${account.label}`);
      assert.equal(app.planName(account), run('planName(__account)'), `${name}: plan of ${account.label}`);
    }
    for (const provider of app.providers(snapshot)) {
      const mine = app.pool(snapshot, provider, showFable);
      web.__provider = provider;
      const theirs = run('(() => { const p = pool(__provider); return {level: p.level, weighted: p.weighted, ready: p.ready.map((a) => a.id), windows: p.windows.map((w) => ({name: w.name, left: w.left, next: w.next && w.next.account.id}))}; })()');
      assert.deepEqual({ level: mine.level, weighted: mine.weighted, ready: mine.ready.map((a) => a.id),
        windows: mine.windows.map((w) => ({ name: w.name, left: w.left, next: w.next && w.next.account.id })) }, theirs, `${name}: ${provider} pool`);
    }
    const issues = app.issues(snapshot, null, showFable).map((issue) => ({ title: issue.title, text: issue.text, tone: issue.tone, critical: Boolean(issue.critical) }));
    const webIssues = run('issues().map((issue) => ({title: issue.title, text: issue.text, tone: issue.tone, critical: Boolean(issue.critical)}))')
      .map((issue) => ({ ...issue, title: issue.title.replace(/'/g, '’'), text: issue.text.replace(/'/g, '’').replace(' Each one is reported.', '') }));
    assert.deepEqual(issues, webIssues, `${name}: issues`);
  }
  console.log(`ok  ${name}: ${snapshot.accounts.length} accounts, states, windows, pools and issues match the web dashboard`);
}

const files = process.argv.slice(2);
if (!files.length) check('mock hub', mockSnapshot());
for (const file of files) check(path.basename(file), JSON.parse(fs.readFileSync(file, 'utf8')));
