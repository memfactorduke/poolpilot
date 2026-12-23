"""Sienna's menu bar and Settings extension: the Claude pool as the core apps' second pool.

The core menu bar app (menubar/subpool_menubar.py) and Settings window (menubar/subpool_settings.py) keep the
generic two-pool plumbing: a second DataSource, the strip with both numbers, the switcher tiles, the pool switcher
and the `pool` parameter on their model builders. Everything that is Claude by name or by content lives here, behind
one PoolUI object: the status file, the colours and the mark, the words (accounts, Anthropic, claude.ai), the
credits (usage credits and their policy, the last resort, the guard's mismatch warning), the Claude Code route, the
pooled desktop app, the install card and the sign-in flow of the Setup assistant, and the read-only Claude lane's
copy in the Lanes pane.

`load(mb) -> PoolUI` is called by the menu bar module once it is fully defined (PyObjC is up); the Settings module
calls `PoolUI.settings_loaded(st)` after its own definitions. The core reads the members it needs from the object
and never a Claude literal. Tests load this module through mb.POOL_UI['claude'].module.

Everything below `parse_desktop` up to `PoolUI` is pure over the fields (the add-on's tests load it without AppKit).
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from pathlib import Path

mb = None    # the menu bar module

POOL = 'claude'
POOL_DIR = Path.home() / '.subpool'
# The Claude pool (a second CLIProxyAPI instance for Claude Code). Installed means claude-status.json exists and does
# not say "installed": false; without it the item and the popover are the Codex pool's alone.
STATUS_FILE = POOL_DIR / 'state' / 'claude-status.json'
HISTORY_FILE = POOL_DIR / 'state' / 'claude-history.jsonl'
DOCS = POOL_DIR / 'addons' / 'sienna' / 'docs' / 'SIENNA.md'
DOCS_URL = 'https://github.com/memfactorduke/codex-load-balancer/blob/main/addons/sienna/docs/SIENNA.md'
USAGE_URL = 'https://claude.ai/settings/usage'   # opened in the browser from a seat's menu, never fetched
LAUNCHER = 'claude-pool'      # starts Claude Code through the pool (written by `subpool claude install`)

SCOPE = {'all': 'all accounts', 'regular': 'regular accounts'}   # the Claude pool calls its seats accounts
SIGN_IN_ENDED = 'Anthropic ended this sign-in'
# Claude plans ("pro", "max_5x", "max_20x", "team", "team_premium", "claude_max", ...); the size is the weight.
PLAN_NAMES = (('enterprise', 'Enterprise'), ('team_premium', 'Team Premium'), ('team', 'Team'),
              ('max', 'Max'), ('pro', 'Pro'), ('free', 'Free'))
CORAL = (0xAA5034, 0xEE8E6F, 0xC15F3C, 0xEE8E6F)   # text light, text dark, fill light, fill dark
MARK = ('com.anthropic.claudefordesktop', ('TrayIconTemplate@3x.png', 'TrayIconTemplate@2x.png', 'TrayIconTemplate.png'))
MARK_SCALE = 1.1   # the spark (thin, even thickened) overhangs the glyph box by 0.55 pt a side (see mb.MARK_SCALE)
ROUTES = ('pool', 'direct')          # claude-status.json pool.route: where new Claude Code sessions go
STALE_AFTER_S = 180


@dataclass
class Scoped:
    """A Claude weekly cap that covers one model family (the Fable weekly limit)."""
    name: str
    used: float | None
    reset_at: dt.datetime | None


@dataclass
class Credits:
    """A Claude account's usage credits (extra usage) and subpool's policy for them."""
    enabled: bool                # turned on for the account at claude.ai
    used: float | None           # spent this month, in `currency`
    limit: float | None          # the account's monthly limit
    policy: str = 'off'          # off (park at the plan limit) | last-resort (spend only when every account is out)
    cap: float | None = None     # last-resort: subpool parks it once `used` reaches this
    currency: str = 'USD'
    spending: bool | None = None  # the guard says it is on credits right now (None: an older guard didn't say)
    mismatch: bool = False       # the guard: policy off, yet claude.ai says credits are on (see credits_mismatch)

    @property
    def last_resort(self) -> bool:
        return self.policy == 'last-resort'


def parse_credits(d) -> Credits | None:
    """claude-status.json's credits{enabled, used, limit, policy, cap[, currency, spending, mismatch]}. A file from
    an older guard has no `mismatch`: then there is none to warn about."""
    d = mb.as_dict(d)
    if not d:
        return None
    policy = mb.as_str(d.get('policy')).lower().replace('_', '-')
    return Credits(enabled=d.get('enabled') is True, used=mb.as_num(d.get('used')), limit=mb.as_num(d.get('limit')),
                   policy=policy if policy in ('off', 'last-resort') else 'off', cap=mb.as_num(d.get('cap')),
                   currency=mb.as_str(d.get('currency'), 'USD') or 'USD',
                   spending=d['spending'] is True if isinstance(d.get('spending'), bool) else None,
                   mismatch=d.get('mismatch') is True)


def parse_scoped(d) -> list:
    out = []
    for x in mb.as_list(d.get('scoped')):
        x = mb.as_dict(x)
        name = mb.as_str(x.get('name')) or \
            mb.as_str(mb.as_dict(mb.as_dict(x.get('scope')).get('model')).get('display_name'))
        used = mb.clamp_pct(mb.as_num(x.get('used')))
        if name and used is not None:
            out.append(Scoped(name, used, mb.parse_time(x.get('reset_at'))))
    return out


def credits(seat):
    """The account's Credits (the core seat's `extra`), or None."""
    return getattr(seat, 'extra', None)


# -- the pooled Claude desktop app: claude-status.json's pool.desktop (addons/sienna/docs/DESKTOP.md) ------------------------
#
# The guard's Claude pass writes the block every minute and `subpool claude desktop …` patches it at once. Two
# things are kept apart, and the control never confuses them: configured_mode is what the app's files say (the
# mode the app opens in next time), running_mode is evidence from the running process's own log (never inferred
# from the files). "On the pool" appears only with running_mode pooled. A file from a guard without the block
# has no Desktop, and the control is not drawn; nor is it when the Claude app is not on this Mac (the backend's
# "Claude app not found" error). Everything below parse_desktop is a pure function over the fields, so the tests
# load it without AppKit.

DESKTOP_MODES = ('pooled', 'claudeai', 'other', 'none', 'unknown')
DESKTOP_RUNNING = ('pooled', '3p', 'other', 'claudeai', 'fallback', 'unknown')
DESKTOP_LABELS = (('Pooled', 'pooled'), ('Claude.ai', 'claudeai'))   # the two segments: (label, value)
DESKTOP_APP_MISSING = 'Claude app not found'                          # the backend's error when the app is not installed


@dataclass
class Desktop:
    configured_mode: str = 'unknown'      # pooled | claudeai | other | none | unknown (the files)
    chooser_disabled: bool = False        # the applied entry hides the Claude.ai sign-in (only with other)
    applied_name: str = ''                # the applied configuration's name ("Pool" is subpool's)
    running_mode: str | None = None       # pooled | 3p | other | claudeai | fallback | unknown; None: not running
    running_host: str = ''
    app_running: bool = False
    app_started_at: str = ''
    app_bundle_ok: bool = True            # False: a process named Claude runs from elsewhere (running_* unknown)
    restart_required: bool = False        # the running app started before the last change
    owned_drift: bool = False             # the "Pool" entry's owned fields were edited in the app
    current: bool = False                 # the "Pool" entry is what subpool would write today
    port_ok: bool = False                 # ... and points at the Claude pool's port
    credits_ok: bool | None = None        # every account that can serve has credits off (or a capped last resort)
    credits_problems: list = field(default_factory=list)   # the backend's reasons, one line each
    accepted_credits: list = field(default_factory=list)   # [{label, cap}]: capped last-resort paid use accepted
    txn_pending: bool = False             # a change was interrupted (subpool claude desktop rollback)
    txn_classes: dict | None = None
    pool_seen_desktop_at: str = ''        # the pool admitted a request from this app process
    app_version: str = ''
    base_url: str = ''
    old_3p_logs: str = ''
    checked_at: str = ''
    last_backup: str = ''
    import_on: bool = False               # the one-time claude.ai history import is unlocked in the pooled app
    errors: list = field(default_factory=list)


@dataclass
class DesktopView:
    """What the control shows: the selected segment (None: neither), whether it can be used, the caption, an
    action (doctor | reopen | setup) and extra lines, each (text, warning)."""
    selected: str | None
    enabled: bool
    caption: str
    action: str | None = None
    lines: list = field(default_factory=list)


@dataclass
class PoolExtra:
    """What claude-status.json's pool block says beyond the core's fields (the core Model's `extra`)."""
    route: str = ''              # pool | direct (pool.route: where new Claude Code sessions go)
    client: str = ''             # the Claude Code version (pool.claude_code)
    desktop: Desktop | None = None   # the pooled desktop app (pool.desktop); None from an older guard


def money(v, currency: str = 'USD') -> str:
    """'$31', '$112.40' (cents only when there are any); other currencies as 'EUR 31' (the core's money(), pure
    here so the tests load the desktop helpers without AppKit)."""
    if v is None:
        return '—'
    text = f'{v:,.0f}' if abs(v - round(v)) < 0.005 else f'{v:,.2f}'
    return f'${text}' if currency.upper() == 'USD' else f'{currency.upper()} {text}'


def parse_desktop(d) -> Desktop | None:
    """pool.desktop as the guard writes it; None without the block (an older guard). Never raises on odd values."""
    if not isinstance(d, dict):
        return None

    def text(key):
        v = d.get(key)
        return v if isinstance(v, str) else ''

    def flag(key, default=False):
        v = d.get(key)
        return v if isinstance(v, bool) else default

    mode = text('configured_mode')
    running = d.get('running_mode')
    if running is not None:
        running = running if isinstance(running, str) and running in DESKTOP_RUNNING else 'unknown'
    credits_ok = d.get('credits_ok')
    owned = d.get('owned') if isinstance(d.get('owned'), dict) else {}
    imp = owned.get('claudeAiImport') if isinstance(owned.get('claudeAiImport'), dict) else {}
    accepted = [{'label': a.get('label'), 'cap': a.get('cap')} for a in (d.get('accepted_credits') or [])
                if isinstance(a, dict) and isinstance(a.get('label'), str)]
    return Desktop(configured_mode=mode if mode in DESKTOP_MODES else 'unknown',
                   chooser_disabled=flag('chooser_disabled'), applied_name=text('applied_name'),
                   running_mode=running, running_host=text('running_host'), app_running=flag('app_running'),
                   app_started_at=text('app_started_at'), app_bundle_ok=flag('app_bundle_ok', True),
                   restart_required=flag('restart_required'), owned_drift=flag('owned_drift'),
                   current=flag('current'), port_ok=flag('port_ok'),
                   credits_ok=credits_ok if isinstance(credits_ok, bool) else None,
                   credits_problems=[p for p in (d.get('credits_problems') or []) if isinstance(p, str)],
                   accepted_credits=accepted, txn_pending=flag('txn_pending'),
                   txn_classes=d.get('txn_classes') if isinstance(d.get('txn_classes'), dict) else None,
                   pool_seen_desktop_at=text('pool_seen_desktop_at'), app_version=text('app_version'),
                   base_url=text('base_url'), old_3p_logs=text('old_3p_logs'), checked_at=text('checked_at'),
                   last_backup=text('last_backup'), import_on=imp.get('enabled') is True,
                   errors=[e for e in (d.get('errors') or []) if isinstance(e, str)])


def desktop_shown(d: Desktop | None) -> bool:
    """The control is drawn only with the block (a guard that writes it) and the Claude app on this Mac."""
    return d is not None and not any(DESKTOP_APP_MISSING in e for e in d.errors)


def desktop_credit_labels(problems: list) -> tuple:
    """(accounts with credits on at claude.ai, accounts without a fresh reading) from the backend's lines."""
    on, stale = [], []
    for p in problems:
        if p.startswith('credits on at claude.ai for '):
            on.append(p[len('credits on at claude.ai for '):].split(':', 1)[0])
        elif p.startswith('no fresh credits reading for '):
            stale.append(p[len('no fresh credits reading for '):].split(':', 1)[0])
    return on, stale


def join_labels(labels: list) -> str:
    return ', '.join(labels[:-1]) + ' and ' + labels[-1] if len(labels) > 1 else ''.join(labels)


def desktop_credit_lines(d: Desktop) -> list:
    """The credit warnings under a pooled desktop, each (text, warning): credits on at claude.ai (the pooled app
    can spend them, and a proxy can't stop every paid request), no fresh reading, and paid use the owner accepted
    with a cap."""
    lines = []
    if d.credits_ok is False:
        on, stale = desktop_credit_labels(d.credits_problems)
        if on:
            lines.append((f'Credits on at claude.ai for {join_labels(on)} · the pooled app can spend them', True))
        elif stale:
            lines.append((f'No fresh credits reading for {join_labels(stale)} · wait for the guard’s next poll',
                          True))
        elif d.credits_problems:
            lines.append(('No account can serve the desktop app', True))
    for a in d.accepted_credits:
        cap = a.get('cap')
        capped = f', up to {money(cap)}' if isinstance(cap, (int, float)) and not isinstance(cap, bool) else ''
        lines.append((f'Paid use accepted on {a["label"]}{capped} · the pooled app can spend credits', False))
    return lines


def desktop_view(d: Desktop, busy: str | None = None) -> DesktopView:
    """The control's state from the block, honest about configured vs running (the table in DESKTOP_3P.md §7.1).
    busy: what the app is doing right now (a command runs): the control is greyed and the caption is that."""
    mode = d.configured_mode
    selected = mode if mode in ('pooled', 'claudeai') else 'claudeai' if mode == 'none' else None
    if busy:
        return DesktopView(selected, False, busy)
    if d.txn_pending:
        return DesktopView(selected, False, 'A change was interrupted', 'doctor')
    if mode == 'unknown':
        return DesktopView(None, False, 'Can’t read the app’s settings', 'doctor')
    if mode == 'none':
        return DesktopView('claudeai', True, 'Not set up', 'setup')
    if mode == 'other':
        if d.chooser_disabled:
            return DesktopView(None, True, 'Another configuration is applied in the app · it hides the Claude.ai '
                                           'sign-in', 'doctor')
        return DesktopView(None, True, 'Another configuration is applied in the app')
    pooled = mode == 'pooled'
    lines, action = [], None
    if pooled:
        lines = desktop_credit_lines(d)
        if d.owned_drift:
            lines.append(('The “Pool” configuration was edited in the app', False))
        elif not d.port_ok:
            lines.append(('The “Pool” configuration points at another port', False))
        elif not d.current:
            lines.append(('The “Pool” configuration is out of date', False))
    where = 'the pool' if pooled else 'Claude.ai'
    rm = d.running_mode
    if not d.app_running:
        caption = 'Configured for the pool · opens on the pool next time' if pooled else 'Configured for Claude.ai'
    elif not d.app_bundle_ok:
        caption, action = 'A process named Claude runs from another path', 'doctor'
    elif d.restart_required:
        caption, action = f'Configured for {where} · reopen Claude to switch', 'reopen'
    elif rm == 'fallback':
        caption, action = 'Claude fell back to standard mode', 'doctor'
    elif pooled:
        if rm == 'pooled':
            caption = 'On the pool · Chat, Cowork and Code · history in Claude-3p' + \
                (' · answering' if d.pool_seen_desktop_at else '')
        elif rm == '3p':
            caption = 'In pooled mode · the pool’s address is confirmed on the first request'
        elif rm == 'other':
            caption, action = 'Running on another address, not the pool', 'doctor'
        else:
            caption = 'Configured for the pool · nothing seen from the app yet'
    elif rm == 'claudeai':
        caption = 'On its own claude.ai account'
    elif rm in ('pooled', '3p', 'other'):
        caption, action = 'Configured for Claude.ai · the running app is still in pooled mode', 'reopen'
    else:
        caption = 'Configured for Claude.ai · nothing seen from the app yet'
    if action is None and pooled and (d.owned_drift or not d.port_ok or not d.current):
        action = 'doctor'
    return DesktopView(selected, True, caption, action, lines)


def desktop_refusal(d: Desktop, target: str, pool_down: bool = False) -> str:
    """Why `subpool claude desktop <target>` would refuse, in its own words, before Claude is quit for nothing
    ('' when nothing known stands in the way; the command checks again, and its ✗ line shows if it refuses). The
    GUI never passes --reclaim: that is a deliberate terminal choice, and the line names it."""
    if d.txn_pending:
        return ('A change was interrupted before it finished. Run Doctor; subpool claude desktop rollback '
                'recovers it.')
    if target == 'pooled':
        if d.credits_ok is False and d.credits_problems:
            return '\n'.join(p[:1].upper() + p[1:] for p in d.credits_problems)
        if d.owned_drift:
            return ('The “Pool” configuration was edited in the app. In Terminal, subpool claude desktop '
                    'pooled --reclaim overwrites the edits after a backup; or leave it as it is.')
        if pool_down:
            return 'The Claude pool is down: the app would open on a pool that can’t answer. Run Doctor.'
    elif target == 'claudeai' and d.chooser_disabled:
        return (f'“{d.applied_name or "The applied configuration"}” hides the Claude.ai sign-in: the app '
                'opens in pooled mode on it whatever the mode file says. Apply another configuration or delete it '
                'in Developer → Configure Third-Party Inference…')
    return ''


def desktop_confirm(target: str, d: Desktop) -> tuple:
    """(title, body, button) of the confirm before a switch or a reopen. Claude quits and opens again, so the body
    says so (or just opens, when it is not running); the switch's body says what moves and what stays."""
    running = d.app_running
    if target == 'pooled':
        opens = 'Claude quits and opens again on the pool.' if running else 'Claude opens on the pool.'
        return ('Switch the desktop app to the pool?',
                f'{opens} Chat, local Cowork and Code then use the pool’s accounts, switching accounts between '
                'requests. Mobile and web sync, cloud Cowork, Remote Control and Claude in Chrome stay with the '
                'Claude.ai mode.' + (' Finish what you are doing in Claude first.' if running else ''), 'Switch')
    if target == 'claudeai':
        opens = 'Claude quits and opens again signed in to its own account.' if running else \
            'Claude opens signed in to its own account.'
        return ('Go back to Claude.ai?',
                f'{opens} Pooled conversations stay in the pool history. Sign-ins the pooled app made (MCP servers, '
                'the import) stay stored there until you use the app’s own “Go back to Claude.ai”. '
                'Switch back any time.', 'Go Back')
    if target == 'import':
        opens = 'Claude quits and opens again' if running else 'Claude opens'
        return ('Import claude.ai history?',
                f'subpool unlocks the import in the “Pool” configuration, and {opens} on the pool. Then, '
                'in Claude, Settings → Import & export → Import… brings your claude.ai chats and projects over once. '
                'The wizard signs in to claude.ai on its own and stores that sign-in in the pooled profile; the '
                'app’s “Go back to Claude.ai” clears it.', 'Import')
    return ('Reopen Claude now?', 'Claude quits and opens again in the configured mode. Finish what you are doing '
                                  'in Claude first.', 'Reopen')


def desktop_command(target: str) -> list:
    """The command behind a confirmed choice: always --relaunch (subpool quits and reopens Claude itself) and
    --yes (the confirm was this GUI's); never --reclaim or a credits override."""
    if target == 'reopen':
        return ['claude', 'desktop', 'relaunch', '--yes']
    if target == 'import':
        return ['claude', 'desktop', 'pooled', '--import', '--relaunch', '--yes']
    return ['claude', 'desktop', target, '--relaunch', '--yes']


def desktop_busy_text(target: str) -> str:
    return {'pooled': 'Switching Claude to the pool…', 'claudeai': 'Sending Claude back to Claude.ai…',
            'import': 'Unlocking the import and reopening Claude…'}.get(target, 'Reopening Claude…')


def desktop_closing(out: str, code: int, err: str) -> str:
    """What to say when the command ends: its closing line ('Claude opened on the pool'), else its ✗ line."""
    if code == 0:
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return (lines[-1] if lines else 'Done').rstrip('.')
    line = (err or f'subpool claude desktop failed (exit {code})').strip()
    return line[2:] if line.startswith('✗ ') else line


def desktop_tip_suffix(d: Desktop | None) -> str:
    """The menu bar tooltip's word on the desktop app: pooled, or a switch waiting for a reopen."""
    if not desktop_shown(d):
        return ''
    if d.restart_required:
        return ' · desktop switch pending'
    return ' · desktop pooled' if d.configured_mode == 'pooled' else ''


def model_desktop(m) -> Desktop | None:
    x = getattr(m, 'extra', None)
    return x.desktop if isinstance(x, PoolExtra) else None


def model_route(m) -> str:
    x = getattr(m, 'extra', None)
    return x.route if isinstance(x, PoolExtra) else ''


def installed(raw: dict | None, problem: str, age: float | None = None) -> bool:
    """The Claude pool is installed: claude-status.json exists (a half-written or unreadable one counts) and its
    pool.installed is true. A file without the key (an older writer) counts only while it is fresh (age: seconds
    since it was written). `subpool claude uninstall` leaves "installed": false or removes the file."""
    if raw is None:
        return problem != mb.NO_FILE
    flag = mb.as_dict(raw.get('pool')).get('installed')
    if isinstance(flag, bool):
        return flag
    return age is not None and age <= STALE_AFTER_S


# -- credits copy, shared by the popover and Settings -------------------------------------------------------

MISMATCH_LINE = 'Turn credits off at claude.ai (Settings → Usage)'   # the row's one line; the tip says why


def credits_mismatch(seat) -> bool:
    """The guard's warning (claude-status.json's credits.mismatch): the account's credit policy is Off, yet
    claude.ai's last usage reading says its usage credits are on. Parking is not enough, since a proxy can't stop
    every paid request (fast mode, a Fable turn past its cap: billed before any response), so only turning them off
    at claude.ai closes it. Doctor reports it as an error; the rows show it, a parked account's too. A file from an
    older guard has no flag, and so no warning (an account with credits on and policy off then gets the quieter
    'not used by the pool' line)."""
    c = getattr(seat, 'extra', None)
    return bool(c and c.mismatch)


def mismatch_text(label: str) -> str:
    """The warning in full, where there is room for it: the row's tooltip, and Settings."""
    return (f'Usage credits are on at claude.ai for {label}: turn them off there (Settings → Usage). '
            'subpool can’t stop every paid request.')


def credits_line(seat, spending: bool | None = None) -> tuple[str, bool] | None:
    """A Claude account's credits line and whether it is spending now, worded alike in the popover and in Settings
    (which passes `spending`): 'Spending credits · $112 of $150 cap'; the last resort 'Credits: last resort · $31 of
    $150 cap' ('Credits: last resort, cap $150' before any spend, '… · off at claude.ai' while claude.ai has its
    credits off, and just 'Credits · …' under a parked line that already says last resort); an account whose
    credits are on at claude.ai but whose policy is off, 'Credits on at claude.ai · not used by the pool', or when
    the guard flags that as a mismatch, the warning 'Turn credits off at claude.ai (Settings → Usage)'."""
    c = credits(seat)
    if c is None:
        return None
    cur = c.currency
    cap = money(c.cap, cur) if c.cap is not None else None
    if seat.spending if spending is None else spending:
        return f'Spending credits · {money(c.used, cur)}' + (f' of {cap} cap' if cap else ''), True
    if credits_mismatch(seat):
        return MISMATCH_LINE, False
    if c.last_resort:
        spent = bool(c.enabled and c.used)
        amount = (f'{money(c.used, cur)} of {cap} cap' if cap else f'{money(c.used, cur)} used') if spent else \
            (f'cap {cap}' if cap else '')
        off = ' · off at claude.ai' if not c.enabled else ''
        if seat.state == 'parked' and 'last resort' in (seat.detail or '').lower():   # said on the line above
            return 'Credits' + (f' · {amount}' if amount else '') + off, False
        return 'Credits: last resort' + ((' · ' if spent else ', ') + amount if amount else '') + off, False
    if c.enabled:
        return 'Credits on at claude.ai · not used by the pool', False
    return None


def credits_tip(seat) -> str:
    c = credits(seat)
    if credits_mismatch(seat):
        return mismatch_text(seat.label)
    if c is None or not (c.enabled or c.last_resort):
        return ''
    if c.last_resort:
        return ('Credits: last resort. Used only after every account’s plan quota is spent, the reserve’s '
                'included; subpool stops it at the cap.')
    return ('Usage credits are on for this account at claude.ai. Its credit policy is Off: subpool parks it at its '
            'plan limit instead of spending them.')


LAST_RESORT_ITEM = 'Serves once every other account is out'   # the menu's line in place of Enable; the tip says why


def last_resort_parked(seat) -> bool:
    """A Claude account parked by its last-resort credit policy. It stays parked until every other account's plan
    quota is spent, the reserve's included, and `subpool claude enable` refuses to override that (it overrides a
    credits-off park only), so the menu and Settings offer no Enable for it and say when it serves instead."""
    c = getattr(seat, 'extra', None)
    return seat.provider == POOL and seat.state == 'parked' and bool(c and c.last_resort)


def last_resort_tip(label: str, reserve: bool = False) -> str:
    """Why there is no Enable, where there is room for it: the menu item's tooltip. The reserve's own line skips
    'the reserve's included'."""
    others = 'every other account’s plan quota is spent' + ('' if reserve else ', the reserve’s included')
    return (f'{label} is the last resort: subpool brings it back once {others}. Enable can’t override that; '
            'change its credit policy in Settings → Balancing.')


# ══════════════════════════════════════════════════════════════════════════════════════════════════════
# The PoolUI: what the core menu bar app reads
# ══════════════════════════════════════════════════════════════════════════════════════════════════════

class PoolUI:
    """The Claude pool for the core apps. Members are read by name (menubar/subpool_menubar.py, section 1 lists
    them); the Settings members below `settings_loaded` are read by menubar/subpool_settings.py."""
    id = POOL
    aliases = ('sienna',)          # `--pool sienna` (the add-on's id) means this pool too
    product_scope = 'CLI'
    title = 'Claude'               # 'Claude Pool', the switcher tile, the tooltip
    noun = 'account'               # what the pool calls a seat
    account_title = 'Claude'       # 'Add a Claude account…', the Setup switcher's segment
    status_file = STATUS_FILE
    history_file = HISTORY_FILE
    docs_path = DOCS
    docs_url = DOCS_URL
    colors = CORAL
    mark = MARK
    mark_scale = MARK_SCALE
    mark_px = None                 # the template is read at its own pixels
    scope_words = SCOPE
    plan_names = PLAN_NAMES
    sign_in_ended_text = SIGN_IN_ENDED
    sign_in_site = 'claude.ai'
    alarm_word = 'Credits'         # the pill while an account spends credits
    history_alarm_key = 'credits'  # claude-history.jsonl's per-sample flag
    week_key = 'seven_day'         # the weekly window's other name in claude-status.json
    short_key = 'five_hour'        # the 5-hour window
    chart_area = 0.2
    compact_usage = True           # never try ' left' on every figure of a multi-window usage line
    command_prefix = ('claude',)   # `subpool claude …`
    add_account_title = 'Add a Claude account…'
    switcher_blurb = 'the Claude pool (Claude accounts, for Claude Code)'
    serving_tip = 'New sessions land on this account'
    session_word = 'sessions'
    module = None                  # set by the loader: this module

    # -- parsing ----------------------------------------------------------------------------------------
    @staticmethod
    def installed(raw, problem, age=None) -> bool:
        return installed(raw, problem, age)

    @staticmethod
    def parse_seat(d: dict, seat, now: dt.datetime | None = None):
        """Adds what a Claude account has beyond a Codex seat: the scoped caps, the credits and whether it is
        spending them now (the normalised alarm the core reads)."""
        seat.scoped = parse_scoped(d)
        c = seat.extra = parse_credits(d.get('credits'))
        if c is not None and c.spending is None and now is not None:
            # a file without the guard's spending flag: a last-resort account serving past a used-up window
            c.spending = c.last_resort and c.enabled and seat.at_limit(now)
        seat.spending = bool(c and seat.serving and c.spending)

    @staticmethod
    def parse_pool(pool: dict) -> PoolExtra:
        route = mb.as_str(pool.get('route')).lower()
        return PoolExtra(route=route if route in ROUTES else '',
                         client=mb.as_str(pool.get('claude_code')) or mb.as_str(pool.get('claude_code_version')),
                         desktop=parse_desktop(pool.get('desktop')))

    # -- the mark and the glyph -----------------------------------------------------------------------------
    @staticmethod
    def mark_alpha(rgba: bytes, w: int, h: int, filename: str) -> bytes:
        """The Claude app's own menu bar template: its alpha, thickened by a pixel (the rays are too thin to cover
        a pixel at menu bar size)."""
        return mb.dilate_alpha(rgba[3::4], w, h, mb.spark_dilation(filename))

    @staticmethod
    def draw_glyph(p, cx: float, cy: float, size: float, weight: float):
        """The plain drawn mark: an eight-ray asterisk (four strokes through the centre) on the path p."""
        r = size / 2 - weight / 2 + 0.2
        for i in range(4):
            a = math.radians(i * 45)
            dx, dy = math.cos(a) * r, math.sin(a) * r
            p.moveToPoint_((cx - dx, cy - dy))
            p.lineToPoint_((cx + dx, cy + dy))

    # -- words in the item, the tiles and the rows -------------------------------------------------------------
    @staticmethod
    def tip_suffix(m) -> str:
        return desktop_tip_suffix(model_desktop(m))

    @staticmethod
    def spending_line(seat) -> str:
        """The strip tooltip's word on the last resort: 'Max B on credits, $31 of $150'."""
        c = credits(seat)
        return f'{seat.label} on credits, {money(c.used, c.currency)} of {money(c.cap, c.currency)}'

    @staticmethod
    def version_text(m) -> str:
        x = getattr(m, 'extra', None)
        return f'Claude Code {x.client}' if isinstance(x, PoolExtra) and x.client else ''

    @staticmethod
    def seat_right_text(seat, now) -> str | None:
        """The limit that binds is the one whose reset matters: '5h resets in 2h 10m'. None: the core's line."""
        if seat.state in mb.OUT_STATES + ('parked',):
            return None
        label, used, at = mb.seat_windows(seat)[mb.binding_window(seat)]
        if at and at > now and label != 'Week' and (used or 0) > 0:
            return f'{label} resets in {mb.fmt_span((at - now).total_seconds())}'
        return None

    @staticmethod
    def seat_lines(seat, m, stale: bool, has_detail: bool) -> list:
        """The row's extra lines after a blocked/re-login line: why the guard parked the account, then its credits
        (the guard's credits mismatch as a warning line, with the full sentence in the row's tooltip). Each is
        (SF Symbol, its colour, text, text colour)."""
        C = mb.C
        extra = []
        if not has_detail and seat.state == 'parked' and seat.detail:
            extra.append(('pause.circle.fill', C.secondary() if stale else C.orange(), seat.detail, C.secondary()))
        credit = credits_line(seat)
        if credit:
            text, hot = credit
            if credits_mismatch(seat):   # a warning, drawn like 'Re-login soon': orange triangle, calm grey text
                extra.append(('exclamationmark.triangle.fill', C.secondary() if stale else C.orange(), text,
                              C.secondary()))
            else:
                extra.append(('creditcard.fill' if hot else 'creditcard', C.secondary() if stale or not hot else
                              C.orange(), text, C.orange_text() if hot and not stale else C.secondary()))
        return extra

    @staticmethod
    def seat_tip(seat) -> str:
        return credits_tip(seat)

    @staticmethod
    def hero_lines(m) -> list:
        """Under the summary line: what makes a Claude account change, its 5-hour window and a per-model weekly cap
        (Fable). Each (text, font, colour)."""
        lines = []
        serving = m.serving if m.serving_now else None
        if serving is None:
            return lines
        if serving.short and serving.short.used is not None:
            at = serving.short.reset_at
            when = f' · resets in {mb.fmt_span((at - m.now).total_seconds())}' if at and at > m.now else ''
            lines.append((f'5-hour window {mb.fmt_pct(m.shown(serving.short.used))} {m.word} on {serving.label}'
                          f'{when}', mb.font(11), mb.C.secondary()))
        for sc in serving.scoped:
            lines.append((f'{sc.name} weekly {mb.fmt_pct(m.shown(sc.used))} {m.word} on {serving.label}',
                          mb.font(11), mb.C.secondary()))
        return lines

    @staticmethod
    def banner_copy(m):
        """(title, body, (button title, action) or a list of them, or None)."""
        spend = m.spending
        d = model_desktop(m)
        if m.status not in mb.BANNER_STATES and spend is not None:
            c = credits(spend)
            return ('Spending usage credits',
                    f'Every plan quota is spent, the reserve’s included, so {spend.label} is on credits as the '
                    f'last resort: {money(c.used, c.currency)} of its {money(c.cap, c.currency)} cap. subpool '
                    f'stops it at the cap.', None)
        if m.status == 'down':
            if desktop_shown(d) and d.configured_mode == 'pooled':
                return ('Claude pool is down', 'The desktop app is pooled and can’t answer until the pool is '
                        'back; running Claude Code sessions can’t reach it either.',
                        [('Run Doctor', 'doctor'), ('Back to Claude.ai', ('desktop', 'claudeai'))])
            return ('Claude pool is down', 'Running sessions can’t reach it. New claude-pool sessions start '
                    'direct, on Claude Code’s own login, until it is back.', ('Run Doctor', 'doctor'))
        if m.status == 'stale':
            return ('Claude pool not reporting',
                    'The guard has stopped writing claude-status.json, so these numbers may be out of date.',
                    ('Run Doctor', 'doctor'))
        if m.status == 'empty':
            return ('No accounts in the Claude pool', 'The Claude pool is running but has no accounts yet.',
                    ('Add Account…', 'addaccount'))
        body = {mb.NO_FILE: 'There is no claude-status.json yet. The guard writes one every minute.',
                mb.INCOMPLETE: 'claude-status.json is incomplete.'}.get(m.problem, f'{m.problem}.')
        return 'Claude pool not reporting', body, ('Run Doctor', 'doctor')

    # -- the popover footer: the route and the desktop app --------------------------------------------------
    @staticmethod
    def footer_rows(lay, y: float, row_h: float, f) -> float:
        y = route_row(lay, y, row_h, f)
        return y

    # -- the account menu and its actions ----------------------------------------------------------------------
    @staticmethod
    def seat_rotation_item(seat):
        """In place of Enable/Disable: (title, symbol, verb or None, tooltip), or None for the core's items."""
        if last_resort_parked(seat):   # `subpool claude enable` refuses; say when the guard brings it back instead
            return LAST_RESORT_ITEM, 'pause.circle', None, last_resort_tip(seat.label, seat.reserve)
        return None

    @staticmethod
    def seat_menu_extra(seat) -> list:
        """After a separator: (title, symbol, verb). Opens in the browser, for whichever claude.ai account it is
        signed in to."""
        return [('Open claude.ai usage page', 'safari', 'usage')]

    @staticmethod
    def seat_action(verb: str, seat, app) -> bool:
        if verb == 'usage':
            app.popover.performClose_(None)
            mb.spawn(['/usr/bin/open', USAGE_URL])
            return True
        return False

    @staticmethod
    def enable_parked_text(label: str, when: str) -> str:
        return (f'subpool parked {label} so that it doesn’t spend usage credits. Enabling it overrides its '
                f'credit policy until the limit resets{when}, and it may spend credits.')

    @staticmethod
    def handle_region(kind: str, value, app) -> bool:
        """A click on a region the core doesn't know: the route control and the desktop control."""
        if kind == 'route':
            m = app.model
            if m is not None and value != model_route(m) and confirm_route(app, value):
                app.say(f'Sending new Claude Code sessions {"through the pool" if value == "pool" else "direct"}…')
                mb.run_subpool(['claude', 'route', value], lambda code, err: app.after_action(
                    'New Claude Code sessions go ' + ('through the pool' if value == 'pool' else 'direct'),
                    'route', code, err))
            return True
        if kind == 'desktop':
            desktop_action(app, value)
            return True
        return False


# -- the popover's Claude rows -------------------------------------------------------------------------------

def route_row(lay, y, row_h, f) -> float:
    """Claude tab: where new Claude Code sessions go, as a two-segment control (Pool | Direct). Choosing the
    other one asks first, then runs `subpool claude route pool|direct`; running sessions stay where they are."""
    PAD, C = mb.PAD, mb.C
    lay.add(mb.draw_symbol, 'arrow.triangle.branch', PAD + 8, y + row_h / 2, 13, C.label(), mb.NSFontWeightRegular)
    lay.text('Claude Code route', PAD + 26, y + (row_h - mb.line_height(f)) / 2, f, C.label())
    lay.segmented(y, row_h, 'route', (('Pool', 'pool'), ('Direct', 'direct')), model_route(lay.m), {
        'pool': 'New Claude Code sessions go through the pool (claude-pool)',
        'direct': 'New Claude Code sessions go direct, on Claude Code’s own login'})
    return y + row_h


# -- the popover's actions (the controller is `app`) -------------------------------------------------------------

def alert(title: str, body: str, ok: str, cancel: str = 'Cancel'):
    a = mb.NSAlert.alloc().init()
    a.setMessageText_(title)
    a.setInformativeText_(body)
    a.addButtonWithTitle_(ok)
    a.addButtonWithTitle_(cancel)
    return a


def confirm_route(app, value: str) -> bool:
    """Route: Pool / Direct changes where new Claude Code sessions go; ask first."""
    if value == 'direct':
        a = alert('Send new Claude Code sessions direct?',
                  'New sessions use Claude Code’s own login instead of the Claude pool. Sessions that are '
                  'running stay where they are. You can switch back here at any time.', 'Go Direct')
    else:
        a = alert('Send new Claude Code sessions through the pool?',
                  'New sessions go through the Claude pool again. Sessions that are running stay where they are.',
                  'Use the Pool')
    app.popover.performClose_(None)
    mb.activate_app()
    return a.runModal() == mb.NSAlertFirstButtonReturn


def desktop_action(app, value: str):
    """A click on the control: a segment (pooled | claudeai), Set Up… (the Pooled confirm), Reopen Claude…
    or Run Doctor. A switch asks first, then runs the command with --relaunch --yes; what subpool would
    refuse (credits on at claude.ai, an interrupted change, an edited "Pool" entry) is said here first, in its
    words, so Claude is not quit for nothing."""
    m = app.model
    d = model_desktop(m) if m is not None and m.pool == POOL else None
    if d is None or app.busy:
        return
    if value == 'doctor':
        app.run_action('doctor')
        return
    view = desktop_view(d)
    target = 'pooled' if value == 'setup' else value
    if target in ('pooled', 'claudeai'):
        if not view.enabled or (value != 'setup' and target == d.configured_mode):
            return
        refusal = desktop_refusal(d, target, pool_down=m.status == 'down')
        if refusal:
            refuse_desktop(app, target, refusal)
            return
    elif target != 'reopen':
        return
    if confirm_desktop(app, target, d):
        desktop_run(app, target)


def desktop_run(app, target: str):
    app.busy = desktop_busy_text(target)
    app.say(app.busy)

    def done(code, err, out):
        app.busy = None
        app.say(desktop_closing(out, code, err))
        if code == 0:
            mb.run_subpool(['guard'], lambda c, e: app.refresh(force=True))   # the running mode, once logged
        else:
            app.refresh(force=True)   # the command patched claude-status.json before it gave up
    mb.run_subpool(desktop_command(target), done, want_out=True)


def confirm_desktop(app, target: str, d: Desktop) -> bool:
    title, body, ok = desktop_confirm(target, d)
    a = alert(title, body, ok)
    app.popover.performClose_(None)
    mb.activate_app()
    return a.runModal() == mb.NSAlertFirstButtonReturn


def refuse_desktop(app, target: str, why: str):
    """subpool would refuse: its reason, and Run Doctor (which says how to fix it) or OK."""
    a = alert('Can’t switch the desktop app to the pool yet' if target == 'pooled' else
              'Can’t send the desktop app back to Claude.ai yet', why, 'Run Doctor', 'OK')
    app.popover.performClose_(None)
    mb.activate_app()
    if a.runModal() == mb.NSAlertFirstButtonReturn:
        mb.open_in_terminal(mb.cp_command('doctor'))

