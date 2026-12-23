const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(process.argv[2] || 'web/app.js', 'utf8');
const boot = source.indexOf('\nselectPage(location.hash.slice(1));');
const code = source.slice(0, boot) + '\n' + source.slice(source.indexOf('function queueSignIn'));

const match = (n, s) => {
  if (s.startsWith('#')) return n.id === s.slice(1);
  const m = s.match(/^([\w-]*)((?:\.[\w-]+)*)(?:\[([\w-]+)(?:="([^"]*)")?\])?$/);
  if (!m) return false;
  const [, tag, cls, attr, val] = m;
  if (tag && n.tagName !== tag) return false;
  if (cls && !cls.slice(1).split('.').every(c => (n.className || '').split(' ').includes(c))) return false;
  if (!attr) return true;
  const cur = attr.startsWith('data-') ? n.dataset[attr.slice(5).replace(/-./g, x => x[1].toUpperCase())] : n.attrs[attr];
  return val !== undefined ? cur === val : cur !== undefined;
};

function loadApp({autoCreate = true} = {}) {
  const elements = new Map(), timers = new Map(), frames = new Map();
  let tid = 0, allowAuto = true;
  class Element {
    constructor(tag = 'div') {
      Object.assign(this, {tagName: tag, children: [], dataset: {}, attrs: {}, handlers: {}, style: {setProperty() {}}, hidden: false, disabled: false, value: ''});
      this.classList = {
        add: c => this.classList.toggle(c, true), remove: c => this.classList.toggle(c, false),
        contains: c => (this.className || '').split(' ').includes(c),
        toggle: (c, f) => { const s = new Set((this.className || '').split(' ').filter(Boolean)); (f ?? !s.has(c)) ? s.add(c) : s.delete(c); this.className = [...s].join(' '); },
      };
    }
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'disabled') this.disabled = true; }
    getAttribute(k) { return this.attrs[k] ?? null; }
    removeAttribute(k) { delete this.attrs[k]; if (k === 'href') delete this.href; }
    addEventListener(e, fn) { this.handlers[e] = fn; }
    append(...nodes) { for (const n of nodes) { if (n instanceof Element) n.parent = this; this.children.push(n); } }
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
    set textContent(v) { this.children = [String(v)]; }
    get textContent() { return this.children.map(c => c instanceof Element ? c.textContent : c).join(''); }
    contains(n) { return n === this || this.children.some(c => c instanceof Element && c.contains(n)); }
    focus() { if (!this.disabled) document.activeElement = this; }
    showModal() { this.open = true; }
    setCustomValidity(m) { this.validationMessage = m; }
    reportValidity() { return !this.validationMessage && Boolean(this.value.trim()); }
    querySelector(s) { return this.querySelectorAll(s)[0] || null; }
    querySelectorAll(s) { return this.children.flatMap(c => c instanceof Element ? [...(match(c, s) ? [c] : []), ...c.querySelectorAll(s)] : []); }
  }
  const body = new Element('body');
  const el = id => elements.get(id) || (n => (n.id = id, elements.set(id, n), body.append(n), n))(new Element());
  const document = {
    body, activeElement: body, createElement: t => new Element(t), createElementNS: (_, t) => new Element(t),
    getElementById: id => body.querySelector('#' + id) || (allowAuto ? el(id) : null),
    querySelectorAll: s => body.querySelectorAll(s), addEventListener() {},
  };
  const ctx = vm.createContext({
    document, window: {addEventListener() {}, scrollTo() {}}, Node: Element, URL, URLSearchParams, AbortSignal, Response, Date, console,
    location: {hash: '', origin: 'https://hub.invalid'}, history: {replaceState() {}},
    getComputedStyle: () => ({display: 'none'}), ResizeObserver: class { observe() {} },
    setTimeout: cb => (timers.set(++tid, cb), tid), clearTimeout: id => timers.delete(id),
    requestAnimationFrame: cb => (frames.set(++tid, cb), tid), cancelAnimationFrame: id => frames.delete(id),
    setInterval: cb => (ctx.tick = cb, ++tid), clearInterval() {},
  });
  vm.runInContext(code, ctx);
  allowAuto = autoCreate;
  const queue = () => { const r = []; ctx.request = (route, body) => new Promise((resolve, reject) => r.push({route, body, resolve, reject})); return r; };
  return Object.assign(ctx, {run: c => vm.runInContext(c, ctx), el, timers, frames, Element, queue});
}

function runTest(fn) {
  let done = false;
  fn().then(() => { done = true; }, e => { console.error(e); process.exitCode = 1; });
  process.on('beforeExit', () => { if (!done && !process.exitCode) { console.error('Test hung'); process.exitCode = 1; } });
}

module.exports = {loadApp, flush: () => new Promise(r => setImmediate(r)), runTest};
