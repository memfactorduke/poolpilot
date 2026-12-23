"""Subpool's native presentation, connected to the private PoolPilot hub."""
from __future__ import annotations

import datetime as dt
import fcntl
import gzip
import hashlib
import http.client
import importlib.util
import io
import json
import re
import os
from pathlib import Path
import select
import ssl
import sys
import threading
import time
from urllib.error import HTTPError
from Foundation import NSURL
from urllib.parse import parse_qs, urlsplit
from signin import NativeSignIn

ROOT = Path(__file__).resolve().parent
STATE = Path.home() / 'Library' / 'Application Support' / 'PoolPilot'
STATE.mkdir(parents=True, exist_ok=True)
BASE = os.environ.get('POOLPILOT_URL', 'https://openclaws-mac-mini.tailc90c8f.ts.net:8319').rstrip('/')


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mb = load_module('poolpilot_subpool', ROOT / 'vendor' / 'subpool_menubar.py')
claude = load_module('poolpilot_claude', ROOT / 'vendor' / 'claude_ext.py')
claude.mb = mb

def _is_idle_socket_usable(conn):
    """Return False if an idle keep-alive socket is closed, errored, or has unread EOF/alert bytes."""
    sock = getattr(conn, 'sock', None)
    if sock is None:
        return False
    try:
        fd = sock.fileno()
        if fd < 0:
            return False
        if hasattr(select, 'poll'):
            poller = select.poll()
            poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
            if poller.poll(0):
                return False
        else:
            readable, _, errored = select.select([sock], [], [sock], 0)
            if readable or errored:
                return False
        if hasattr(sock, 'pending') and sock.pending() > 0:
            return False
        return True
    except (OSError, ValueError):
        return False


class _ConnectionPool:
    """Thread-safe pool of persistent HTTP/HTTPS keep-alive connections."""

    def __init__(self, max_idle=2, idle_ttl=12.0):
        self._lock = threading.Lock()
        self._idle = []
        self._max_idle = max_idle
        self._idle_ttl = idle_ttl
        self._ssl_context = None

    def _context(self):
        if self._ssl_context is None:
            self._ssl_context = ssl.create_default_context()
        return self._ssl_context

    def _connect(self, key, timeout):
        scheme, host, port = key
        if scheme == 'https':
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._context())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def acquire(self, key, timeout, allow_reuse=True):
        if not allow_reuse:
            return self._connect(key, timeout), False
        now = time.monotonic()
        stale = []
        conn = None
        with self._lock:
            kept = []
            for item_key, item_conn, last_used in self._idle:
                if now - last_used > self._idle_ttl:
                    stale.append(item_conn)
                elif conn is None and item_key == key:
                    if _is_idle_socket_usable(item_conn):
                        conn = item_conn
                    else:
                        stale.append(item_conn)
                else:
                    kept.append((item_key, item_conn, last_used))
            self._idle = kept
        for item_conn in stale:
            try:
                item_conn.close()
            except OSError:
                pass
        if conn is not None:
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    pass
            return conn, True
        return self._connect(key, timeout), False

    def release(self, key, conn):
        dropped = None
        with self._lock:
            if len(self._idle) >= self._max_idle:
                dropped = self._idle.pop(0)[1]
            self._idle.append((key, conn, time.monotonic()))
        if dropped is not None:
            try:
                dropped.close()
            except OSError:
                pass

    def close_all(self):
        with self._lock:
            conns = [item[1] for item in self._idle]
            self._idle.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass


_HTTP_POOL = _ConnectionPool()


def request(path, body=None, timeout=12):
    url = BASE + '/' + path.lstrip('/')
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if scheme not in ('http', 'https') or not host:
        raise ValueError(f'Invalid hub URL: {url}')
    port = parsed.port or (443 if scheme == 'https' else 80)
    key = (scheme, host, port)
    target = (parsed.path or '/') + (f'?{parsed.query}' if parsed.query else '')
    method = 'GET' if body is None else 'POST'
    headers = {'Accept': 'application/json', 'Accept-Encoding': 'gzip', 'Connection': 'keep-alive'}
    data = None
    if body is not None:
        headers.update({'Content-Type': 'application/json', 'Origin': BASE})
        data = json.dumps(body).encode()
    # Never reuse an idle pooled socket for non-idempotent POST requests, which could fail with
    # RemoteDisconnected if the hub closed the keep-alive socket right before the write.
    allow_reuse = method == 'GET'
    for attempt in range(2):
        conn, reused = _HTTP_POOL.acquire(key, timeout, allow_reuse=allow_reuse)
        keep = False
        try:
            conn.request(method, target, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status, reason, resp_headers = response.status, response.reason, response.headers
            keep = not response.will_close and resp_headers.get('Connection', '').lower() != 'close'
        except (http.client.HTTPException, OSError):
            try:
                conn.close()
            except OSError:
                pass
            if reused and method == 'GET' and attempt == 0:
                continue
            raise
        if keep:
            _HTTP_POOL.release(key, conn)
        else:
            try:
                conn.close()
            except OSError:
                pass
        if resp_headers.get('Content-Encoding', '').lower() == 'gzip' and raw:
            raw = gzip.decompress(raw)
        if status >= 400:
            raise HTTPError(url, status, reason, resp_headers, io.BytesIO(raw))
        return json.loads(raw.decode('utf-8'))


def hub_error(error):
    """The hub's own sentence for a rejected action, e.g. 'IB-AI has no banked resets.'"""
    try:
        message = json.loads(error.read()).get('error')
    except (OSError, ValueError, AttributeError):
        message = None
    return message if isinstance(message, str) and message else f'The hub rejected this (HTTP {error.code}).'


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def reset_time(value):
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
    return value if isinstance(value, str) else None


def quota_window(row, key, minutes):
    quota = row.get('quota', {}).get(key, {})
    return {'used': quota.get('used'), 'reset_at': reset_time(quota.get('reset')), 'window_min': minutes}


FABLE = re.compile(r'fable\b', re.IGNORECASE)   # the Fable weekly limit's name, matched as Claude Code matches it


def show_fable(snapshot):
    """The hub's shared Fable setting: on unless the hub says it's off (a hub without the setting shows it)."""
    display = snapshot.get('display')
    return not (isinstance(display, dict) and display.get('show_fable') is False)


def fable_resets(snapshot, identifier):
    """A Claude seat's Fable resets from the hub's last read: (count, soonest expiry, what one would refill now).

    A Fable reset refills the Fable cap and returns what Fable used to the week; on Team seats it also clears the
    5-hour window. A figure the hub doesn't have counts as having use; the hub checks live figures before claiming."""
    row = next((row for row in snapshot.get('accounts') or [] if isinstance(row, dict) and row.get('id') == identifier), None)
    resets = (row or {}).get('fable_resets') or {}
    count = resets.get('available') if isinstance(resets.get('available'), int) else 0
    if not count or row.get('requires_sign_in') or row.get('disabled') or row.get('paused'):
        return 0, None, []
    quota = row.get('quota') or {}

    def spent(key):
        used = (quota.get(key) or {}).get('used') if key else None
        return not isinstance(used, (int, float)) or used > 0
    refills = ['fable'] if spent(next((key for key in quota if FABLE.match(key)), None)) else []
    if resets.get('clears_session') and spent('Session'):
        refills.append('session')
    return count, mb.parse_time(reset_time(resets.get('next_expiry'))), refills


def held_reason(row):
    """Why the hub holds a ready account out, from its drain note ('Held out · reserve keeps 75% of its week, 78%
    left · back in 1d 21h'): 'Reserve keeps 75% of its week, 78% left'. Empty when the hub isn't holding it out.
    The note's own return time is left off; the row's right text keeps that one current."""
    if row.get('status') != 'Held out':
        return ''
    note = str((row.get('drain') or {}).get('note') or '')
    parts = [part for part in note.split(' · ') if part and part != 'Held out' and not part.startswith('back ')]
    reason = ' · '.join(parts)
    return reason[:1].upper() + reason[1:] if reason else 'Held out of rotation by the hub'


def seat_record(row, fable=True):
    week = quota_window(row, 'Weekly', 10080)
    short = quota_window(row, 'Session', 300)
    exhausted = any((window['used'] or 0) >= 100 for window in (week, short))
    # Only a lost sign-in needs a re-login. An unavailable account that is still signed in is
    # rate-limited or backing off, and comes back on its own.
    signed_out = row.get('requires_sign_in') is True or row.get('status') == 'Sign-in required'
    state = ('disabled' if not row.get('enabled', True) else
             'blocked' if signed_out else
             'cooldown' if not row.get('available') and (row.get('status') == 'Held out' or not exhausted) else
             'exhausted' if exhausted else 'ready')
    until = next((w['reset_at'] for w in (short, week) if (w['used'] or 0) >= 100), None)
    if not row.get('available') and state in mb.OUT_STATES:
        until = reset_time(row.get('cooldown_until')) or until
    plan, weight = row.get('plan', ''), row.get('weight')
    return {'name': row['id'], 'label': row['label'], 'provider': row['provider'],
            'state': state, 'detail': row.get('status', '') if state == 'blocked' else '',
            # Held out by the hub (a reserve at its floor, or an account that would bill extra usage): not spent,
            # so the menu says why instead of 'Out'.
            'held': held_reason(row) if state == 'cooldown' else '',
            'priority': row.get('priority', 0), 'reserve': row.get('reserve', False),
            'plan': plan, 'weight': weight, 'capacity_known': row.get('capacity_known', False),
            'week': week, 'short': short,
            'until': until,
            # Banked usage resets (Codex and Claude): the core draws the ↺ count and offers one when the seat is out.
            # A signed-out or disabled account can't use one, so it shows none.
            'resets': {'available': int((row.get('resets') or {}).get('available') or 0)
                       if state not in ('blocked', 'disabled') else 0,
                       'next_expiry': reset_time((row.get('resets') or {}).get('next_expiry'))},
            'scoped': [{'name': key, 'used': value.get('used'), 'reset_at': reset_time(value.get('reset'))}
                       for key, value in row.get('quota', {}).items()
                       if key not in ('Session', 'Weekly') and (fable or not FABLE.match(key))]}


def estimate_capacity(seats):
    """Give accounts of unknown size a typical weight so the pool percentage always shows."""
    known = sorted(seat['weight'] for seat in seats
                   if seat['capacity_known'] and isinstance(seat['weight'], (int, float)) and seat['weight'] > 0)
    typical = known[len(known) // 2] if known else 1
    for seat in seats:
        if not seat['capacity_known'] or not isinstance(seat['weight'], (int, float)) or seat['weight'] <= 0:
            seat.update(capacity_known=True, weight=typical, capacity_estimated=True)
    return seats


HISTORY_RETENTION_S = 8 * 86400
HISTORY_MAX_BUCKETS = 288
HISTORY_RECENT_WINDOW_S = 24 * 3600
HISTORY_RECENT_BUCKET_S = 600
HISTORY_OLDER_BUCKET_S = 4500
HISTORY_COMPACT_EVERY = 288
HISTORY_COMPACT_MAX_BYTES = 64 * 1024


def _hash_membership(membership_json):
    return hashlib.sha256(membership_json.encode('utf-8')).hexdigest()[:16]


def _membership_signature(seats):
    membership = sorted((seat.name, seat.weight, seat.state != 'disabled') for seat in seats)
    return _hash_membership(json.dumps(membership))


def _compact_history_records(records, now_t):
    cutoff = now_t - HISTORY_RETENTION_S
    kept = [r for r in records if r['t'] > cutoff]
    if len(kept) <= HISTORY_MAX_BUCKETS:
        kept.sort(key=lambda r: r['t'])
        return kept
    recent_cutoff = now_t - HISTORY_RECENT_WINDOW_S
    older_buckets = {}
    recent_buckets = {}
    for rec in kept:
        t = rec['t']
        if t < recent_cutoff:
            key = int(t // HISTORY_OLDER_BUCKET_S)
            target = older_buckets
        else:
            key = int(t // HISTORY_RECENT_BUCKET_S)
            target = recent_buckets
        prev = target.get(key)
        if prev is None or t >= prev['t']:
            if prev is not None and prev.get('reserve') and not rec.get('reserve'):
                rec = {**rec, 'reserve': True}
            target[key] = rec
        elif rec.get('reserve') and not prev.get('reserve'):
            target[key] = {**prev, 'reserve': True}
    merged = sorted((*older_buckets.values(), *recent_buckets.values()), key=lambda r: r['t'])
    return merged[-HISTORY_MAX_BUCKETS:]


class Hub:
    def __init__(self):
        self.snapshot = {}
        self.error = None
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self._history_state = {}

    def fetch(self):
        with self.lock:
            snapshot = request('api/status')
            if not isinstance(snapshot.get('accounts'), list) or not isinstance(snapshot.get('updated_at'), (int, float)):
                raise ValueError('Invalid hub status')
            for provider in ('codex', 'claude'):
                seats = estimate_capacity([seat_record(row, show_fable(snapshot)) for row in snapshot['accounts']
                                           if row['provider'] == provider])
                seats.sort(key=lambda seat: -seat['priority'])
                regular = [seat for seat in seats if not seat['reserve']]
                ready = lambda seat: seat['state'] == 'ready'
                reserve = not any(map(ready, regular)) and any(ready(seat) for seat in seats if seat['reserve'])
                raw = {'generated_at': reset_time(snapshot['updated_at']), 'seats': seats,
                       'pool': {'running': snapshot.get('proxy_ok') is True, 'headline': display_scope(),
                                'display': display_mode(), 'reserve_in_use': reserve}}
                atomic_json(STATE / f'{provider}-status.json', raw)
                self.record_history(provider, raw)
            self.snapshot = snapshot
            self.error = None

    def _load_history_state(self, provider, path):
        ring = []
        membership_sig = None
        legacy_membership = None
        last_t = None
        needs_compact = False
        try:
            st = path.stat()
            needs_compact = st.st_size > HISTORY_COMPACT_MAX_BYTES
            with open(path, 'rb') as handle:
                for raw_line in handle:
                    try:
                        entry = json.loads(raw_line)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    if entry.get('meta') == 'membership':
                        v = entry.get('v')
                        if isinstance(v, str):
                            membership_sig = v
                            legacy_membership = None
                        continue
                    t = entry.get('t')
                    if not isinstance(t, (int, float)):
                        continue
                    if 'membership' in entry and isinstance(entry['membership'], str):
                        legacy_membership = entry['membership']
                        needs_compact = True
                    rec = {'t': float(t), 'all': entry.get('all'), 'used': entry.get('used'),
                           'reserve': bool(entry.get('reserve'))}
                    last_t = rec['t'] if last_t is None or rec['t'] > last_t else last_t
                    ring.append(rec)
                    if len(ring) >= HISTORY_MAX_BUCKETS * 2:
                        ring = _compact_history_records(ring, last_t)
        except OSError:
            pass
        if ring and last_t is not None:
            ring = _compact_history_records(ring, last_t)
        if legacy_membership is not None:
            membership_sig = _hash_membership(legacy_membership)
        state = {'path': path, 'ring': ring, 'last_t': last_t, 'membership': membership_sig,
                 'appends': 0, 'needs_compact': needs_compact}
        self._history_state[provider] = state
        return state

    @staticmethod
    def _write_compacted_history(path, membership_sig, ring):
        temporary = path.with_suffix('.tmp')
        with open(temporary, 'w', encoding='utf-8') as handle:
            if membership_sig is not None:
                handle.write(json.dumps({'meta': 'membership', 'v': membership_sig}, separators=(',', ':')) + '\n')
            for sample in ring:
                handle.write(json.dumps(sample, separators=(',', ':')) + '\n')
        temporary.replace(path)

    def record_history(self, provider, raw):
        path = STATE / f'{provider}-history.jsonl'
        state = self._history_state.get(provider)
        if state is None or state['path'] != path:
            state = self._load_history_state(provider, path)
        generated = mb.parse_time(raw['generated_at']).timestamp()
        if state['last_t'] is not None and generated <= state['last_t'] + 55:
            return
        seats = [mb.parse_seat(seat) for seat in raw['seats']]
        all_used = mb.weighted_used([seat for seat in seats if seat.state != 'disabled'])
        regular_used = mb.weighted_used([seat for seat in seats if not seat.reserve and seat.state != 'disabled'])
        signature = _membership_signature(seats)
        sample = {'t': generated, 'all': all_used, 'used': regular_used,
                  'reserve': bool(raw['pool']['reserve_in_use'])}
        membership_changed = state['membership'] is not None and state['membership'] != signature
        if membership_changed:
            state['ring'] = [sample]
            state['membership'] = signature
            state['last_t'] = generated
            state['appends'] = 0
            state['needs_compact'] = False
            self._write_compacted_history(path, signature, state['ring'])
            return
        first_file = state['membership'] is None and not path.exists()
        state['membership'] = signature
        state['last_t'] = generated
        state['ring'].append(sample)
        if len(state['ring']) > HISTORY_MAX_BUCKETS:
            state['ring'] = _compact_history_records(state['ring'], generated)
        state['appends'] += 1
        if first_file or state['needs_compact'] or state['appends'] >= HISTORY_COMPACT_EVERY:
            state['ring'] = _compact_history_records(state['ring'], generated)
            state['appends'] = 0
            state['needs_compact'] = False
            self._write_compacted_history(path, signature, state['ring'])
        else:
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(sample, separators=(',', ':')) + '\n')

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.fetch()
            except Exception as error:
                self.error = f'Mini unavailable over Tailscale ({type(error).__name__})'
            self.wake.wait(15)


def display_mode():
    return mb.NSUserDefaults.standardUserDefaults().stringForKey_('PoolPilotDisplay') or 'left'


def display_scope():
    return mb.NSUserDefaults.standardUserDefaults().stringForKey_('PoolPilotHeadline') or 'all'


hub = Hub()


class ClaudeUI(claude.PoolUI):
    status_file = STATE / 'claude-status.json'
    history_file = STATE / 'claude-history.jsonl'
    footer_items = ()

    @staticmethod
    def installed(raw, problem, age=None):
        return True

    @staticmethod
    def parse_seat(data, seat, now=None):
        if data.get('capacity_estimated'):
            # The weight is only a stand-in for the headline, so the badge does not claim a size.
            seat.plan = mb.plan_badge(data.get('plan', ''), None, claude.PLAN_NAMES)
        seat.scoped = [mb.Scoped(item['name'], item['used'], mb.parse_time(item['reset_at']))
                       for item in data.get('scoped', [])]
        seat.held = data.get('held') or ''

    @staticmethod
    def state_label(seat, text):
        return 'Held out' if getattr(seat, 'held', '') else mb.STATE_PILL.get(seat.state, text)

    @staticmethod
    def seat_lines(seat, m, stale, has_detail):
        held = getattr(seat, 'held', '')
        line = [('pause.circle.fill', mb.C.secondary(), held, mb.C.secondary())] if held else []
        return line + claude.PoolUI.seat_lines(seat, m, stale, has_detail)

    @staticmethod
    def footer_rows(layout, y, row_height, font):
        for symbol, title, action in mb.FOOTER_ROWS:
            y = layout.footer_row(y, row_height, symbol, title, action, font)
        return y

    @staticmethod
    def subtitle(model, updated):
        return updated + ' · Mini online'


mb.register_pool_ui(ClaudeUI())
mb.BUNDLE_ID = 'com.memfactor.poolpilot'
mb.AUTOSAVE_NAME = 'PoolPilot'
mb.SETUP_SHOWN = STATE / 'setup-shown'
mb.FOOTER_ROWS = (
    ('globe', 'Open Web UI', 'web'),
)
mb.APP_ROWS = (('gearshape', 'Settings…', 'settings', '⌘,'),)
# The hub's only disabled accounts are ones paused from the web UI or this menu.
mb.STATE_PILL = {**mb.STATE_PILL, 'disabled': 'Paused'}

original_pool_line = mb.pool_line


def pool_line(model):
    if model.status == 'regular' and model.serving is None:
        ready = sum(seat.available for seat in model.seats)
        return f'{model.name} {mb.fmt_pct(model.shown(model.headline))} {model.word} this week · {ready} ready'
    return original_pool_line(model)


mb.pool_line = pool_line


def seat_right_text(seat, now):
    """Both resets on one line: '5h resets in 2h 31m · week in 1d 8h', or 'Back in 41m · week resets in 5d 9h'."""
    def upcoming(window):
        return window.reset_at if window is not None and window.reset_at and window.reset_at > now else None

    def span(at):
        return mb.fmt_span((at - now).total_seconds())

    week, short = upcoming(seat.week), upcoming(seat.short)
    hours = f'{int(seat.short.minutes or 300) // 60}h' if seat.short is not None else '5h'
    if seat.state in mb.OUT_STATES + ('parked',):
        back = seat.until if seat.until and seat.until > now else None
        if back is None and (seat.state != 'cooldown' or getattr(seat, 'held', '')):
            back = week
        if back is None:
            return 'Back soon'
        # The weekly reset is worth showing only when the account returns before it.
        later = f' · week resets in {span(week)}' if week and (week - back).total_seconds() > 60 else ''
        return f'Back in {span(back)}{later}'
    if short and week:
        return f'{hours} resets in {span(short)} · week in {span(week)}'
    if short:
        return f'{hours} resets in {span(short)}'
    return f'Resets in {span(week)}' if week else ''


mb.seat_right_text = seat_right_text


class PoolLayout(mb.PopoverLayout):
    def compact_hero(self, y):
        self.text(mb.total_text(self.m), mb.PAD, y, mb.font(11), mb.C.secondary(), width=mb.INNER)
        return y + mb.line_height(mb.font(11))

    def subtitle(self):
        return self.toast or hub.error or f'Updated {mb.fmt_age(self.m.age)} · Mini online'

    def banner_copy(self):
        if self.m.status in ('down', 'stale', 'missing'):
            return ('Mini not reporting', 'Check the Mini connection and Tailscale, then refresh.', ('Refresh', 'refresh'))
        return super().banner_copy()


mb.PopoverLayout = PoolLayout


class PoolController(mb.Controller):
    def applicationDidFinishLaunching_(self, notification):
        if self.item is None:
            mb.objc.super(PoolController, self).applicationDidFinishLaunching_(notification)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
        if not self.popover.isShown():
            self.show_popover(self.tab)
        return False

    def init(self):
        self = mb.objc.super(PoolController, self).init()
        if self is None:
            return None
        self.source = mb.DataSource(STATE / 'codex-status.json', STATE / 'codex-history.jsonl')
        self.sources['codex'] = self.source
        self.signin = NativeSignIn(request, self.open_signin_url,
                                   lambda message: mb.AppHelper.callAfter(self.signin_finished, message),
                                   lambda message: mb.AppHelper.callAfter(self.say, message))
        return self

    def application_openURLs_(self, app, urls):
        for url in urls:
            parsed = urlsplit(str(url.absoluteString()))
            query = parse_qs(parsed.query)
            if parsed.scheme != 'poolpilot' or parsed.netloc not in {'reauth', 'add'} or query.get('hub') != [BASE]:
                continue
            session_id = query.get('session', [''])[0]
            if session_id:
                provider = query.get('provider', [''])[0]
                if re.fullmatch(r'[A-Za-z0-9_-]{43}', session_id) and provider in {'codex', 'claude'}:
                    account = {'provider': provider, 'label': query.get('label', ['Account'])[0]}
                    if parsed.netloc == 'reauth':
                        account['id'] = query.get('account', [''])[0]
                    self.dismiss()
                    self.signin.start(account, session_id)
            elif parsed.netloc == 'add':
                provider = query.get('provider', [''])[0]
                label = query.get('label', [''])[0].strip()
                if provider in {'codex', 'claude'} and 1 <= len(label) <= 80:
                    self.signin.start({'provider': provider, 'label': label})
            else:
                identifier = query.get('account', [''])[0]
                self.reauthenticate(identifier)

    @mb.objc.python_method
    def open_signin_url(self, url):
        mb.AppHelper.callAfter(mb.NSWorkspace.sharedWorkspace().openURL_, NSURL.URLWithString_(url))

    @mb.objc.python_method
    def reauthenticate(self, identifier):
        def begin():
            try:
                snapshot = request('api/status')
                account = next(row for row in snapshot['accounts'] if row['id'] == identifier)
                self.signin.start(account)
            except (OSError, ValueError, KeyError, StopIteration):
                mb.AppHelper.callAfter(self.finished, 'This account is unavailable. Refresh the account pool and retry.')
        self.say('Opening account sign-in…')
        self.dismiss()
        threading.Thread(target=begin, daemon=True).start()

    @mb.objc.python_method
    def run_action(self, action):
        if action == 'quit':
            self.signin.cancel()
            hub.stop.set()
            hub.wake.set()
            _HTTP_POOL.close_all()
            mb.NSApplication.sharedApplication().terminate_(None)
        elif action == 'refresh':
            self.background(hub.fetch, 'Refreshing…', 'Updated')
        elif action == 'models':
            self.background(lambda: request('api/refresh', {}), 'Refreshing models…', 'Model refresh queued')
        elif action == 'settings':
            self.settings()
        else:
            self.dismiss()
            mb.NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(BASE + '/#pool'))

    @mb.objc.python_method
    def background(self, operation, doing, done):
        self.say(doing)

        def work():
            try:
                operation()
                hub.fetch()
                message = done
            except Exception as error:
                message = f'Action failed ({type(error).__name__})'
            mb.AppHelper.callAfter(self.finished, message)

        threading.Thread(target=work, daemon=True).start()

    @mb.objc.python_method
    def finished(self, message):
        self.say(message)
        self.refresh(force=True)

    @mb.objc.python_method
    def signin_finished(self, message):
        self.finished(message)
        if message != 'Sign-in cancelled.':
            mb.activate_app()
            self.show_popover(self.tab)

    @mb.objc.python_method
    def seat_menu(self, seat):
        menu = mb.NSMenu.alloc().initWithTitle_(seat.label)
        menu.setAutoenablesItems_(False)
        heading = menu.addItemWithTitle_action_keyEquivalent_(seat.label, None, '')
        heading.setEnabled_(False)
        menu.addItem_(mb.NSMenuItem.separatorItem())
        if seat.resets:
            expiry = f', next expires {mb.fmt_day(seat.reset_expiry)}' if seat.reset_expiry else ''
            reset = menu.addItemWithTitle_action_keyEquivalent_(
                f'Use banked reset… ({seat.resets} banked{expiry})', 'resetSeat:', '')
            reset.setTarget_(self)
            reset.setRepresentedObject_(seat.name)
            reset.setEnabled_(True)
            image = mb.NSImage.imageWithSystemSymbolName_accessibilityDescription_('arrow.counterclockwise.circle', None)
            if image is not None:
                reset.setImage_(image)
        fable_count, fable_expiry, refills = fable_resets(hub.snapshot, seat.name) if seat.provider == 'claude' else (0, None, [])
        if fable_count:
            expiry = f', next expires {mb.fmt_day(fable_expiry)}' if fable_expiry else ''
            title = (f'Use Fable reset… ({fable_count} left{expiry})' if refills
                     else f'Fable reset: nothing to refill ({fable_count} left)')
            fable = menu.addItemWithTitle_action_keyEquivalent_(title, 'resetSeatFable:', '')
            fable.setTarget_(self)
            fable.setRepresentedObject_(seat.name)
            fable.setEnabled_(bool(refills))
            fable.setToolTip_('Refills the Fable limit and returns what Fable used this week to the weekly limit'
                              + (', and resets the 5-hour window' if 'session' in refills else '') + '.' if refills
                              else 'No Fable used this week, so a Fable reset would give nothing back.')
            image = mb.NSImage.imageWithSystemSymbolName_accessibilityDescription_('arrow.counterclockwise.circle', None)
            if image is not None:
                fable.setImage_(image)
        if seat.provider in {'codex', 'claude'}:
            login = menu.addItemWithTitle_action_keyEquivalent_('Reauthenticate…', 'reauthenticateSeat:', '')
            login.setTarget_(self)
            login.setRepresentedObject_(seat.name)
            login.setEnabled_(True)
        if self.signin.active is not None:
            cancel = menu.addItemWithTitle_action_keyEquivalent_('Cancel sign-in', 'cancelSignIn:', '')
            cancel.setTarget_(self)
            cancel.setEnabled_(True)
        item = menu.addItemWithTitle_action_keyEquivalent_('Make regular' if seat.reserve else 'Move to reserve',
                                                          'seatAction:', '')
        item.setTarget_(self)
        item.setRepresentedObject_([seat.name, seat.reserve])
        item.setEnabled_(True)
        paused = seat.state == 'disabled'
        pause = menu.addItemWithTitle_action_keyEquivalent_('Resume' if paused else 'Pause', 'pauseSeat:', '')
        pause.setTarget_(self)
        pause.setRepresentedObject_([seat.name, paused])
        pause.setEnabled_(True)
        image = mb.NSImage.imageWithSystemSymbolName_accessibilityDescription_('play.circle' if paused else 'pause.circle', None)
        if image is not None:
            pause.setImage_(image)
        status = menu.addItemWithTitle_action_keyEquivalent_('Open Web UI', 'openDashboard:', '')
        status.setTarget_(self)
        status.setEnabled_(True)
        return menu

    def seatAction_(self, item):
        identifier, reserved = item.representedObject()
        self.background(lambda: request(f'api/accounts/{identifier}/reserve', {'reserve': not bool(reserved)}),
                        'Updating reserve…', 'Reserve updated')

    def pauseSeat_(self, item):
        identifier, paused = item.representedObject()
        self.background(lambda: request(f'api/accounts/{identifier}/pause', {'paused': not bool(paused)}),
                        'Resuming…' if paused else 'Pausing…', 'Account resumed' if paused else 'Account paused')

    def resetSeatFable_(self, sender):
        identifier = str(sender.representedObject())
        seat = next((s for s in (self.model.seats if self.model else []) if s.name == identifier), None)
        label = seat.label if seat else 'This account'
        count, expiry, refills = fable_resets(hub.snapshot, identifier)
        if not count or not refills:
            return
        alert = mb.NSAlert.alloc().init()
        alert.setMessageText_(f'Use a Fable reset on {label}?')
        session = ' Its 5-hour window resets too.' if 'session' in refills else ''
        alert.setInformativeText_(
            f'{label}\u2019s Fable limit goes back to full and what Fable used this week returns to its weekly limit. '
            f'The weekly reset day stays the same.{session} This uses 1 of {count} Fable reset{"s" if count != 1 else ""}'
            f'{f", the soonest expiring {mb.fmt_day(expiry)}" if expiry else ""}.')
        alert.addButtonWithTitle_('Use Fable Reset')
        alert.addButtonWithTitle_('Cancel')
        self.popover.performClose_(None)
        mb.activate_app()
        if alert.runModal() != mb.NSAlertFirstButtonReturn:
            return
        self.redeem(identifier, label, {'kind': 'fable'})

    def resetSeat_(self, sender):
        identifier = str(sender.representedObject())
        seat = next((s for s in (self.model.seats if self.model else []) if s.name == identifier), None)
        label = seat.label if seat else 'This account'
        if not self.confirm_reset(seat, label):
            return
        self.redeem(identifier, label, {})

    @mb.objc.python_method
    def redeem(self, identifier, label, body):
        self.say(f'Resetting {label}…')

        def work():
            try:
                # Redeeming waits on chatgpt.com or api.anthropic.com, which can take a while; the hub retries once.
                result = request(f'api/accounts/{identifier}/reset', body, timeout=90)
                message = result.get('message') or f'{label} is back to full usage.'
            except HTTPError as error:
                message = hub_error(error)
            except Exception as error:
                message = f'Reset failed ({type(error).__name__})'
            try:
                hub.fetch()
            except Exception:
                pass
            mb.AppHelper.callAfter(self.finished, message)

        threading.Thread(target=work, daemon=True).start()

    def openDashboard_(self, sender):
        self.run_action('web')

    def reauthenticateSeat_(self, sender):
        self.reauthenticate(str(sender.representedObject()))

    def cancelSignIn_(self, sender):
        self.signin.cancel()

    @mb.objc.python_method
    def settings(self):
        self.dismiss()
        alert = mb.NSAlert.alloc().init()
        alert.setMessageText_('PoolPilot settings')
        alert.setInformativeText_('Choose how quota appears in the menu bar and popover.')
        view = mb.NSView.alloc().initWithFrame_(((0, 0), (300, 108)))
        from AppKit import NSButton, NSPopUpButton, NSTextField
        fable_shown = show_fable(hub.snapshot)
        fable = NSButton.checkboxWithTitle_target_action_('Show the Fable weekly limit', None, None)
        fable.setFrame_(((108, 80), (190, 22)))
        fable.setState_(1 if fable_shown else 0)
        fable.setToolTip_('Also changes the web UI: the hub keeps one setting for both.')
        mode = NSPopUpButton.alloc().initWithFrame_pullsDown_(((110, 44), (185, 26)), False)
        mode.addItemsWithTitles_(['Quota left', 'Quota used'])
        mode.selectItemAtIndex_(1 if display_mode() == 'used' else 0)
        scope = NSPopUpButton.alloc().initWithFrame_pullsDown_(((110, 8), (185, 26)), False)
        scope.addItemsWithTitles_(['All seats', 'Regular seats'])
        scope.selectItemAtIndex_(1 if display_scope() == 'regular' else 0)
        for title, y in (('Claude', 81), ('Display', 48), ('Headline', 12)):
            label = NSTextField.labelWithString_(title)
            label.setFrame_(((0, y), (105, 20)))
            view.addSubview_(label)
        view.addSubview_(fable)
        view.addSubview_(mode)
        view.addSubview_(scope)
        alert.setAccessoryView_(view)
        alert.addButtonWithTitle_('Save')
        alert.addButtonWithTitle_('Cancel')
        alert.addButtonWithTitle_('Dashboard…')
        mb.activate_app()
        result = alert.runModal()
        if result == mb.NSAlertFirstButtonReturn:
            defaults = mb.NSUserDefaults.standardUserDefaults()
            defaults.setObject_forKey_('used' if mode.indexOfSelectedItem() else 'left', 'PoolPilotDisplay')
            defaults.setObject_forKey_('regular' if scope.indexOfSelectedItem() else 'all', 'PoolPilotHeadline')
            hub.wake.set()
            wanted = bool(fable.state())
            if wanted != fable_shown:
                # One setting on the hub, so the web UI and every Mac's menu follow it.
                self.background(lambda: request('api/display', {'show_fable': wanted}),
                                'Saving…', 'Fable limit shown' if wanted else 'Fable limit hidden')
        elif result == mb.NSAlertFirstButtonReturn + 2:
            self.run_action('web')


def main():
    mb.patch_bundle_identity()
    mb.NSBundle.mainBundle().infoDictionary()['CFBundleName'] = 'PoolPilot'
    if '--snapshot' in sys.argv:
        if not (STATE / 'codex-status.json').exists():
            hub.fetch()
        arguments = sys.argv[1:] + ['--status', str(STATE / 'codex-status.json'),
                                    '--pool-status', str(STATE / 'claude-status.json'),
                                    '--history', str(STATE / 'codex-history.jsonl'),
                                    '--pool-history', str(STATE / 'claude-history.jsonl')]
        mb.main(arguments)
        return
    singleton = (STATE / 'menu.lock').open('w')
    try:
        fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    threading.Thread(target=hub.run, daemon=True).start()
    # The menu bar shows each pool's real mark, read from the Codex and Claude apps on this Mac. Without
    # an app, its pool falls back to the drawn glyph.
    mb.MARKS = 'app'
    app = mb.NSApplication.sharedApplication()
    app.setActivationPolicy_(mb.NSApplicationActivationPolicyAccessory)
    controller = PoolController.alloc().init()
    app.setDelegate_(controller)
    controller.applicationDidFinishLaunching_(None)
    if '--show' in sys.argv:
        mb.AppHelper.callLater(1, controller.show_popover)
    mb.AppHelper.runEventLoop(unexpectedErrorAlert=lambda: True)


if __name__ == '__main__':
    main()
