// The account model, ported from web/app.js so the phone and the web dashboard always agree on what an account's
// state is, how a pool's remaining quota is weighted, and which issues need the owner. Pure functions only: no React
// Native imports, so `npm run parity` can check them against the web code under plain Node.

import type { Account, AuthEvent, Provider, ResetBank, Snapshot, Stats } from './types';

// ---------------------------------------------------------------------------
// Time and number formatting
// ---------------------------------------------------------------------------

export const clamp = (value: number) => Math.max(0, Math.min(100, value));
export const plural = (count: number, word: string, many = `${word}s`) => `${count} ${count === 1 ? word : many}`;
export const formatCount = (value: number | null | undefined) => Number(value || 0).toLocaleString();
export const percent = (value: number) => (value > 0 && value < 1 ? '<1%' : `${Math.round(value)}%`);

export function toDate(value: unknown): Date | null {
  if (value === null || value === undefined || value === '') return null;
  const text = String(value);
  const iso = text.includes('T') ? text : text.replace(' ', 'T');
  const date = typeof value === 'number' || /^-?\d+(\.\d+)?$/.test(text)
    ? new Date(Number(value) * 1000)
    : new Date(/Z$|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(date.valueOf()) ? null : date;
}

const sameDay = (a: Date, b: Date) => a.toDateString() === b.toDateString();
export const clockTime = (date: Date) => date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });

export function when(date: Date | null): string {
  if (!date) return '—';
  const now = new Date();
  if (sameDay(date, now)) return clockTime(date);
  if (Math.abs(date.valueOf() - now.valueOf()) < 6 * 86400000) {
    return `${date.toLocaleDateString([], { weekday: 'short' })} ${clockTime(date)}`;
  }
  return `${date.toLocaleDateString([], { month: 'short', day: 'numeric' })}, ${clockTime(date)}`;
}

export function dayLabel(date: Date | null) {
  return date ? date.toLocaleDateString([], { month: 'short', day: 'numeric' }) : '—';
}

export function span(seconds: number) {
  const total = Math.abs(seconds);
  if (total < 3600) return `${Math.max(1, Math.floor(total / 60))} min`;
  if (total < 86400) {
    const minutes = Math.floor((total % 3600) / 60);
    return `${Math.floor(total / 3600)} h${minutes ? ` ${minutes} min` : ''}`;
  }
  const hours = Math.floor((total % 86400) / 3600);
  return `${Math.floor(total / 86400)} d${hours ? ` ${hours} h` : ''}`;
}

export function relative(date: Date | null) {
  if (!date) return '';
  const seconds = (date.valueOf() - Date.now()) / 1000;
  if (Math.abs(seconds) < 60) return seconds > 0 ? 'in a moment' : 'just now';
  return seconds > 0 ? `in ${span(seconds)}` : `${span(seconds)} ago`;
}

/** "in 1 h 40 min" within a day, otherwise the day and time. */
export function returnPhrase(date: Date) {
  const ms = date.valueOf() - Date.now();
  return ms > 0 && ms < 86400000 ? relative(date) : when(date);
}

// ---------------------------------------------------------------------------
// Providers and accounts
// ---------------------------------------------------------------------------

export const PROVIDERS: Record<string, { name: string; company: string }> = {
  codex: { name: 'Codex', company: 'OpenAI' },
  claude: { name: 'Claude', company: 'Anthropic' },
  xai: { name: 'xAI', company: 'xAI' },
};
export const PROVIDER_ORDER = ['codex', 'claude', 'xai'];
export const SIGN_IN_PROVIDERS = ['codex', 'claude'];
export const ESSENTIAL_PROVIDERS = ['codex', 'claude'];

export type AccountState = 'ready' | 'reserve' | 'held' | 'limit' | 'signin' | 'down' | 'paused';
export const STATE_LABEL: Record<AccountState, string> = {
  ready: 'Ready', reserve: 'Reserve', held: 'Held out', limit: 'At limit', signin: 'Needs sign-in', down: 'Unavailable', paused: 'Paused',
};

const PLAN_NAMES: Record<string, string> = {
  plus: 'Plus', team: 'Team', pro: 'Pro', prolite: 'Pro Lite', promax: 'Pro Max', free: 'Free', edu: 'Edu',
  enterprise: 'Enterprise', business: 'Business', self_serve_business_prolite: 'Business Pro Lite',
  max: 'Max', max_5x: 'Max 5×', max_20x: 'Max 20×', team_premium: 'Team Premium', ultra: 'Ultra',
};
export const WINDOW_ORDER = ['Session', 'Weekly'];
export const isFable = (name: string) => /^fable\b/i.test(name);

export function providerInfo(provider: Provider) {
  return PROVIDERS[provider] ?? {
    name: provider ? provider[0].toUpperCase() + provider.slice(1) : 'Other',
    company: provider ? provider[0].toUpperCase() + provider.slice(1) : 'Provider',
  };
}
export const providerRank = (provider: Provider) => (PROVIDER_ORDER.indexOf(provider) + 1) || 99;

export function accountsOf(snapshot: Snapshot | null, provider?: Provider): Account[] {
  const all = snapshot?.accounts ?? [];
  return provider ? all.filter((account) => account.provider === provider) : all;
}

export function providers(snapshot: Snapshot | null): Provider[] {
  return [...new Set(accountsOf(snapshot).map((account) => account.provider))]
    .sort((a, b) => providerRank(a) - providerRank(b) || a.localeCompare(b));
}

/** Regular accounts first, in drain order, then by plan weight. */
export function sortAccounts(list: Account[]) {
  return [...list].sort((a, b) => Number(a.reserve) - Number(b.reserve)
    || (a.drain?.position ?? Infinity) - (b.drain?.position ?? Infinity)
    || (b.weight ?? -1) - (a.weight ?? -1) || a.label.localeCompare(b.label));
}

export interface Window { name: string; left: number; reset: Date | null }

export function quotaWindows(account: Account, showFable = true): Window[] {
  const rank = (name: string) => (WINDOW_ORDER.indexOf(name) + 1) || 9;
  return Object.entries(account.quota ?? {})
    .filter(([name, quota]) => quota && quota.used !== null && quota.used !== undefined && Number.isFinite(Number(quota.used))
      && (showFable || !isFable(name)))
    .map(([name, quota]) => ({ name, left: clamp(100 - Number(quota!.used)), reset: toDate(quota!.reset) }))
    .sort((a, b) => rank(a.name) - rank(b.name) || a.name.localeCompare(b.name));
}

/** Only the 5-hour and weekly windows stop an account; a spent per-model cap (Fable) leaves its other models running.
 * With both used up, the one that resets last keeps it out. */
export function exhaustedWindow(account: Account, showFable = true) {
  const resets = (window: Window) => window.reset?.valueOf() ?? Infinity;
  return quotaWindows(account, showFable).filter((window) => WINDOW_ORDER.includes(window.name) && window.left <= 0)
    .sort((a, b) => resets(b) - resets(a))[0] ?? null;
}

export const isPaused = (account: Account) => account.enabled === false;

/** The hub holds a Claude account out on purpose: a reserve that reached the part of its week it keeps, or an account
 * that would be billed for extra usage while another can answer. It puts the account back by itself. */
const heldOut = (account: Account) => /held.?out/i.test(account.status || '');
/** The hub's own words for why, e.g. "reserve keeps 75% of its week, 78% left · back in 1d 21h". */
export const heldReason = (account: Account) => /^Held out · (.+)$/.exec(account.drain?.note ?? '')?.[1] ?? '';

export function accountState(account: Account, showFable = true): AccountState {
  if (isPaused(account)) return 'paused';
  if (account.requires_sign_in) return 'signin';
  // A held reserve waits for its week to reset, even when its 5-hour window is used up too.
  if (heldOut(account) && (account.reserve || !exhaustedWindow(account, showFable))) return 'held';
  if (exhaustedWindow(account, showFable)) return 'limit';
  if (!account.available) return 'down';
  if (account.reserve) return 'reserve';
  return 'ready';
}

export function planName(account: Account) {
  const plan = (account.plan || '').toLowerCase();
  if (!plan) return '';
  return PLAN_NAMES[plan] || account.plan.replace(/_/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase());
}

export const signInSince = (account: Account) => toDate(account.auth?.sign_in_required_since ?? account.sign_in_required_at);
export const tokenExpiry = (account: Account) => toDate(account.auth?.access_token_expires_at ?? account.access_token_expires_at);

export function windowTitle(name: string) {
  return name === 'Session' ? 'Session · 5 h' : name === 'Weekly' ? 'Weekly' : `${name} weekly`;
}

export interface PoolWindow { name: string; left: number; next: { account: Account; window: Window } | null }
export interface PoolSummary {
  all: Account[]; regular: Account[]; weighted: boolean; windows: PoolWindow[]; ready: Account[]; usableReserve: Account[];
  reserve: Account[]; paused: Account[]; signin: Account[]; level: 'off' | 'down' | 'degraded' | 'ok';
}

/** Mirrors the menu: weighted remaining quota of the regular accounts, by plan weight when every weight is known. */
export function pool(snapshot: Snapshot | null, provider: Provider, showFable = true): PoolSummary {
  const all = accountsOf(snapshot, provider);
  const regular = all.filter((account) => !account.reserve && account.enabled !== false);
  const weighted = regular.length > 0 && regular.every((account) => account.capacity_known);
  const order = (name: string) => (WINDOW_ORDER.indexOf(name) + 1) || 9;
  const names = [...new Set(regular.flatMap((account) => quotaWindows(account, showFable).map((window) => window.name)))]
    .sort((a, b) => order(a) - order(b) || a.localeCompare(b));
  const now = Date.now();
  const windows = names.map((name) => {
    const rows = regular
      .map((account) => [account, quotaWindows(account, showFable).find((window) => window.name === name)] as const)
      .filter((row): row is readonly [Account, Window] => Boolean(row[1]));
    let total = 0;
    let sum = 0;
    for (const [account, window] of rows) {
      const weight = weighted ? Math.min(Math.max(Number(account.weight ?? 1), 0), 1e6) : 1;
      total += weight;
      sum += weight * window.left;
    }
    const next = rows.filter(([, window]) => window.left < 100 && window.reset && window.reset.valueOf() > now)
      .sort((a, b) => a[1].reset!.valueOf() - b[1].reset!.valueOf())[0] ?? null;
    return { name, left: total ? sum / total : null, next: next ? { account: next[0], window: next[1] } : null };
  }).filter((window): window is PoolWindow => window.left !== null);
  const usableReserve = all.filter((account) => accountState(account, showFable) === 'reserve');
  const ready = regular.filter((account) => accountState(account, showFable) === 'ready');
  return {
    all, regular, weighted, windows, ready, usableReserve,
    reserve: all.filter((account) => account.reserve && !isPaused(account)),
    paused: all.filter(isPaused),
    signin: all.filter((account) => account.requires_sign_in && !isPaused(account)),
    level: !all.length ? 'off' : !ready.length && !usableReserve.length ? 'down' : ready.length < regular.length ? 'degraded' : 'ok',
  };
}

export function failureCause(account: Account, showFable = true) {
  const state = accountState(account, showFable);
  if (state === 'signin') return 'needs sign-in';
  if (state === 'paused') return 'is paused';
  if (state === 'limit') {
    const back = exhaustedWindow(account, showFable)?.reset;
    return back ? `is at its quota limit until ${when(back)}` : 'is at its quota limit';
  }
  if (state === 'held') return heldReason(account) ? `is held out (${heldReason(account)})` : 'is held out by the hub';
  const expiry = tokenExpiry(account);
  if (expiry && expiry < new Date()) return `is failing (token expired ${dayLabel(expiry)})`;
  return `is failing (the proxy says “${account.status || 'error'}”)`;
}

/** Share of the pool's capacity this account carries, or null when plan sizes are unknown. */
export function capacityShare(snapshot: Snapshot | null, account: Account) {
  if (account.reserve || isPaused(account) || account.weight === null || account.weight === undefined) return null;
  const total = pool(snapshot, account.provider).regular.reduce((sum, item) => sum + Number(item.weight ?? 0), 0);
  return total ? (Number(account.weight) / total) * 100 : null;
}

// ---------------------------------------------------------------------------
// Ultrafast
// ---------------------------------------------------------------------------

export const ultrafastDelivered = (account: Account) => account.ultrafast_check?.verdict !== 'not_delivering';
export const canServeUltrafast = (account: Account, showFable = true) =>
  ['ready', 'reserve'].includes(accountState(account, showFable)) && ultrafastDelivered(account);
export function ultrafastAccounts(snapshot: Snapshot | null, provider: Provider, id: string) {
  return accountsOf(snapshot, provider).filter((account) => account.enabled !== false && (account.ultrafast_models ?? []).includes(id));
}

// ---------------------------------------------------------------------------
// Banked and Fable resets
// ---------------------------------------------------------------------------

export function bankedResets(account: Account): ResetBank | null {
  return ['codex', 'claude'].includes(account.provider) && (account.resets?.available ?? 0) > 0 ? account.resets! : null;
}

export function fableResets(account: Account): ResetBank | null {
  return account.provider === 'claude' && (account.fable_resets?.available ?? 0) > 0 ? account.fable_resets! : null;
}

/** What a Fable reset would give back now: the Fable cap and, on Team seats, the 5-hour window. */
export function fableRefills(account: Account): ('fable' | 'session')[] {
  const resets = fableResets(account);
  if (!resets) return [];
  const used = (name: string) => Number(account.quota?.[name]?.used ?? NaN);
  const fable = Object.keys(account.quota ?? {}).find(isFable);
  const refills: ('fable' | 'session')[] = [];
  if (!fable || !(used(fable) <= 0)) refills.push('fable');
  if (resets.clears_session && !(used('Session') <= 0)) refills.push('session');
  return refills;
}

export function fableEffect(account: Account) {
  const refills = fableRefills(account);
  const fable = Object.keys(account.quota ?? {}).find(isFable);
  const fableUsed = fable ? Math.round(Number(account.quota![fable]!.used)) : null;
  if (!refills.length) {
    return fableResets(account)?.clears_session
      ? 'Nothing to refill: no Fable used this week and the 5-hour window isn’t spent'
      : 'Nothing to refill: no Fable used this week';
  }
  const parts: string[] = [];
  if (refills.includes('fable')) parts.push(`refills Fable${Number.isFinite(fableUsed) ? ` (${fableUsed}% used)` : ''} and returns what Fable used to the week`);
  if (refills.includes('session')) parts.push('resets the 5-hour window');
  return parts.join(', ');
}

// ---------------------------------------------------------------------------
// Issues: one ranked list. Critical ones (nothing can serve a main pool, or the hub is gone) lead the Pool screen.
// ---------------------------------------------------------------------------

/** A hub that just restarted answers before its first pass over the accounts is done: no accounts, and no word from the
 * proxy yet. Once a pass has failed, the proxy really is out of reach. */
const starting = (status: Snapshot) => status.updated_at === null && !status.passes_done;

/** The status to show and save. A restarted hub's lists stay empty until a pass succeeds, so the last ones stand until
 * then. Null when the hub is still starting and there is nothing to show yet. */
export function keepLists(next: Snapshot, last: Snapshot | null): Snapshot | null {
  if (next.updated_at !== null) return next;
  if (!last) return starting(next) ? null : next;
  return { ...next, accounts: last.accounts, models: last.models, proxy_ok: starting(next) ? last.proxy_ok : next.proxy_ok };
}

export type IssueAction = { kind: 'signin'; account: Account } | { kind: 'inspect'; account: Account } | { kind: 'models' };
export interface Issue {
  key: string;
  tone: 'bad' | 'warn';
  critical?: boolean;
  icon: 'alert' | 'key' | 'bolt';
  title: string;
  text: string;
  action?: IssueAction | null;
  accounts?: { account: Account; since: Date | null }[];
}

export function issues(snapshot: Snapshot | null, stats: Stats | null = null, showFable = true): Issue[] {
  const list: Issue[] = [];
  if (!snapshot) return list;
  const fallbackOn = snapshot.speed_policy?.ultrafast_fallback !== false;
  const signInAction = (account: Account): IssueAction | null =>
    SIGN_IN_PROVIDERS.includes(account.provider) ? { kind: 'signin', account } : null;
  const inspect = (account: Account): IssueAction => ({ kind: 'inspect', account });
  if (!snapshot.proxy_ok && !starting(snapshot)) {
    list.push({ key: 'proxy', tone: 'bad', critical: true, icon: 'alert', title: 'The hub can’t reach the proxy.',
      text: 'Requests from your devices fail until it’s back. Account details may be stale.' });
  }
  const down = new Set<Provider>();
  for (const provider of providers(snapshot)) {
    const summary = pool(snapshot, provider, showFable);
    if (summary.level !== 'down') continue;
    down.add(provider);
    const name = providerInfo(provider).name;
    const failing = summary.all.filter((account) => account.enabled !== false);
    const first = failing[0] ?? summary.all[0];
    const text = summary.all.length === 1
      ? `Its only account, ${first.label}, ${failureCause(first, showFable)}. ${name} requests fail until it’s fixed.`
      : !failing.length ? `All ${summary.all.length} of its accounts are paused. ${name} requests fail until you resume one.`
        : `None of its ${summary.all.length} accounts can take requests: ${summary.all.map((account) => `${account.label} ${failureCause(account, showFable)}`).join('; ')}.`;
    list.push({ key: `down-${provider}`, tone: 'bad', critical: ESSENTIAL_PROVIDERS.includes(provider), icon: 'alert',
      title: `${name} is down.`, text,
      action: first.requires_sign_in && !isPaused(first) ? signInAction(first) : inspect(first) });
  }
  const needing = accountsOf(snapshot).filter((account) => account.requires_sign_in && !isPaused(account) && !down.has(account.provider))
    .sort((a, b) => (signInSince(a)?.valueOf() ?? 0) - (signInSince(b)?.valueOf() ?? 0));
  if (needing.length === 1) {
    const [account] = needing;
    const since = signInSince(account);
    const summary = pool(snapshot, account.provider, showFable);
    list.push({ key: 'signin', tone: 'bad', icon: 'key', title: `${account.label} needs sign-in.`,
      text: `It stopped working ${since ? relative(since) : 'recently'}. ${providerInfo(account.provider).name} is serving on ${summary.ready.length} of ${plural(summary.regular.length, 'regular account')}.`,
      action: signInAction(account), accounts: [{ account, since }] });
  } else if (needing.length > 1) {
    const effects = [...new Set(needing.map((account) => account.provider))].map((provider) => {
      const summary = pool(snapshot, provider, showFable);
      return `${providerInfo(provider).name} is serving on ${summary.ready.length} of ${plural(summary.regular.length, 'regular account')}`;
    });
    list.push({ key: 'signin', tone: 'bad', icon: 'key', title: `${needing.length} accounts need sign-in.`, text: `${effects.join('; ')}.`,
      accounts: needing.map((account) => ({ account, since: signInSince(account) })) });
  }
  const unavailable = accountsOf(snapshot).filter((account) => accountState(account, showFable) === 'down' && !down.has(account.provider));
  if (unavailable.length) {
    list.push({ key: 'unavailable', tone: 'bad', icon: 'alert', title: `${plural(unavailable.length, 'account')} unavailable.`,
      text: `${unavailable.map((account) => `${account.label} ${failureCause(account, showFable)}`).join('; ')}. The hub routes around ${unavailable.length === 1 ? 'it' : 'them'}.`,
      action: inspect(unavailable[0]) });
  }
  const seats = accountsOf(snapshot, 'codex').filter((account) => account.ultrafast && account.enabled !== false);
  const seatNames = seats.map((account) => account.label).join(' and ');
  const slow = seats.filter((account) => !ultrafastDelivered(account));
  if (slow.length) {
    const others = seats.filter((account) => canServeUltrafast(account, showFable)).map((account) => account.label).join(' and ');
    list.push({ key: 'ultrafast-slow', tone: 'warn', icon: 'bolt',
      title: `${slow.map((account) => account.label).join(', ')} ${slow.length === 1 ? 'isn’t' : 'aren’t'} getting Ultrafast from OpenAI.`,
      text: `The last speed check ran at ${slow.map((account) => Math.round(account.ultrafast_check?.tok_s ?? 0)).join(' and ')} tokens a second. Ultrafast requests ${others ? `go to ${others}` : fallbackOn ? 'run as Fast' : 'are rejected'} until a check passes. The hub checks again every few hours.`,
      action: inspect(slow[0]) });
  }
  if (seats.length && !seats.some((account) => ['ready', 'reserve'].includes(accountState(account, showFable))) && !down.has('codex')) {
    list.push({ key: 'ultrafast-off', tone: 'warn', icon: 'bolt',
      title: fallbackOn ? 'Ultrafast is running as Fast.' : 'Ultrafast requests are being rejected.',
      text: fallbackOn ? `${seatNames} can’t take requests, so Ultrafast requests run as Fast on other accounts.`
        : `${seatNames} can’t take requests, and fallback is off. Turn it on in Models to run them as Fast instead.`,
      action: { kind: 'models' } });
  } else if ((stats?.fallbacks ?? 0) > 0) {
    const count = Number(stats!.fallbacks);
    list.push({ key: 'ultrafast-fallbacks', tone: 'warn', icon: 'bolt', title: `${plural(count, 'Ultrafast request')} ran as Fast.`,
      text: `In the last 24 h, ${seatNames || 'the Ultrafast account'} couldn’t take ${count === 1 ? 'it' : 'them'}, so another account served ${count === 1 ? 'it' : 'them'} at Fast speed.` });
  }
  if (snapshot.proxy_ok && snapshot.trace_storage_ok === false) {
    list.push({ key: 'traces', tone: 'warn', icon: 'alert', title: 'Trace storage is unavailable.',
      text: 'Requests still route. Traces and traffic resume when ClickHouse is back.' });
  }
  return list.sort((a, b) => Number(Boolean(b.critical)) - Number(Boolean(a.critical)));
}

// ---------------------------------------------------------------------------
// Sign-in history
// ---------------------------------------------------------------------------

export type EventTone = 'good' | 'bad' | 'acc' | 'warn' | 'hollow';
export function eventTone(event: AuthEvent): EventTone {
  if (['completed', 'sign_in_restored'].includes(event.event)) return 'good';
  if (event.event === 'sign_in_required') return 'bad';
  if (['started', 'native_opened', 'callback_received'].includes(event.event)) return 'acc';
  if (['cancelled', 'expired', 'failed', 'interrupted'].includes(event.event)) return 'warn';
  return 'hollow';
}

export function historyEvent(event: AuthEvent) {
  const labels: Record<string, string> = {
    started: event.action === 'add' ? 'Account sign-in started' : 'Sign-in started',
    completed: event.action === 'add' ? 'Account added' : 'Signed in again',
    native_opened: 'Opened in PoolPilot for Mac', callback_received: 'Provider sign-in received',
    cancelled: 'Sign-in cancelled', expired: 'Sign-in window expired', failed: 'Sign-in failed',
    interrupted: 'Interrupted by a restart', observed: 'Account first seen',
    token_expiry_updated: 'Token expiry reported', access_token_expired: 'Access token expired',
    token_refreshed: 'Token renewed', sign_in_required: 'Needs sign-in',
    sign_in_restored: 'Account ready again',
  };
  return labels[event.event] || event.event;
}

export const SOURCES: Record<string, string> = { native: 'Mac app', menu: 'Mac menu', web: 'Web or iPhone', proxy: 'Proxy' };

export function isTokenUpdate(event: AuthEvent) {
  return event.action === 'observation' && !['sign_in_required', 'sign_in_restored'].includes(event.event);
}

/** What the provider said when it refused the token, and how the sign-out sits against earlier events. */
export function signOutLines(event: AuthEvent): string[] {
  const detail = event.detail;
  if (event.event !== 'sign_in_required' || !detail) return [];
  const company = ({ codex: 'OpenAI', claude: 'Anthropic' } as Record<string, string>)[event.provider] || 'Provider';
  const gap = (from: number) => {
    const seconds = event.occurred_at - from;
    return seconds < 60 ? `${Math.max(0, Math.round(seconds))} s` : span(seconds);
  };
  const said = [detail.message && `“${detail.message}”`, detail.code && `(${detail.code})`].filter(Boolean).join(' ');
  const timing = [
    detail.last_good_request_at && `last good request ${gap(detail.last_good_request_at)} before`,
    detail.signed_in_at && `${gap(detail.signed_in_at)} after sign-in`,
    detail.last_refresh_at && `${gap(detail.last_refresh_at)} after token renewal`,
    detail.previous_sign_out_at && `${gap(detail.previous_sign_out_at)} after the previous sign-out`,
  ].filter(Boolean) as string[];
  return [said && `${company}: ${said}`, timing.length && timing.join(' · ').replace(/^./, (c) => c.toUpperCase())]
    .filter(Boolean) as string[];
}

// ---------------------------------------------------------------------------
// Models
// ---------------------------------------------------------------------------

export function modelAvailability(snapshot: Snapshot | null, provider: Provider, id: string, showFable = true) {
  const offering = accountsOf(snapshot, provider).filter((account) => (account.models ?? []).includes(id));
  const ready = offering.filter((account) => accountState(account, showFable) === 'ready').length;
  const reserve = offering.filter((account) => accountState(account, showFable) === 'reserve').length;
  return { offering, ready, reserve,
    phrase: !offering.length ? 'No account offers it' : ready || reserve ? `${ready} ready${reserve ? ` + ${reserve} reserve` : ''}` : 'None ready' };
}

export const hasFastTier = (model: { service_tiers?: { id: string }[] | null }) =>
  (model.service_tiers ?? []).some((tier) => tier.id === 'priority');
