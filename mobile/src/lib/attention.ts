// How the Pool screen presents the issue list from model.ts. Critical issues (the hub, the proxy or a whole pool is
// down) keep a full banner. Everything else becomes one compact row per account in a "Needs attention" list, and a
// reserve account the hub is deliberately holding out to avoid extra charges is only noted on its pool card: it needs
// nothing from the owner.

import {
  accountsOf, accountState, bankedResets, failureCause, heldOut, issues, plural, pool, providerInfo, providers, relative, signInSince,
  SIGN_IN_PROVIDERS, isPaused, type Issue,
} from './model';
import type { Account, Snapshot, Stats } from './types';

export interface AttentionRow {
  key: string;
  tone: 'bad' | 'warn';
  icon: 'key' | 'alert' | 'bolt';
  title: string;
  subtitle: string;
  account?: Account;
  /** What tapping the row's button or the row does. */
  action: 'signin' | 'inspect' | 'models' | null;
}

export interface Attention {
  critical: Issue[];
  rows: AttentionRow[];
  /** One sentence on what the sign-ins and outages cost each pool, e.g. "Codex is serving on 2 of 5 regular accounts." */
  effect: string | null;
  /** Reserve accounts held out to avoid extra charges, by provider. */
  heldOut: Record<string, Account[]>;
  /** How many rows need the owner: the number on the Pool tab's badge. */
  count: number;
}

export function attention(snapshot: Snapshot | null, stats: Stats | null, showFable = true): Attention {
  const list = issues(snapshot, stats, showFable);
  const critical = list.filter((issue) => issue.critical);
  const downProviders = new Set(providers(snapshot).filter((provider) => pool(snapshot, provider, showFable).level === 'down'));
  const rows: AttentionRow[] = [];
  const held: Record<string, Account[]> = {};

  const needing = accountsOf(snapshot).filter((account) => account.requires_sign_in && !isPaused(account) && !downProviders.has(account.provider))
    .sort((a, b) => (signInSince(a)?.valueOf() ?? 0) - (signInSince(b)?.valueOf() ?? 0));
  for (const account of needing) {
    const since = signInSince(account);
    rows.push({ key: `signin-${account.id}`, tone: 'bad', icon: 'key', account, title: `${account.label} needs sign-in`,
      subtitle: `${providerInfo(account.provider).name}${since ? ` · signed out ${relative(since)}` : ''}`,
      action: SIGN_IN_PROVIDERS.includes(account.provider) ? 'signin' : 'inspect' });
  }
  for (const account of accountsOf(snapshot)) {
    if (accountState(account, showFable) !== 'down' || downProviders.has(account.provider)) continue;
    if (heldOut(account) && account.reserve) {
      (held[account.provider] ??= []).push(account);
      continue;
    }
    const cause = failureCause(account, showFable).replace(/^is /, '');
    rows.push({ key: `down-${account.id}`, tone: 'bad', icon: 'alert', account, title: `${account.label} is unavailable`,
      subtitle: `${providerInfo(account.provider).name} · ${cause[0].toUpperCase()}${cause.slice(1)}. The hub routes around it.`, action: 'inspect' });
  }
  for (const account of accountsOf(snapshot)) {
    if (accountState(account, showFable) !== 'limit' || downProviders.has(account.provider)) continue;
    const banked = bankedResets(account)?.available ?? 0;
    if (!banked) continue;
    rows.push({ key: `limit-${account.id}`, tone: 'warn', icon: 'alert', account, title: `${account.label} is at its limit`,
      subtitle: `${providerInfo(account.provider).name} · ${plural(banked, 'banked reset')} ready to bring it back now`, action: 'inspect' });
  }
  // Critical banners and the rows above cover the sign-in and unavailable issues; the rest (Ultrafast, trace storage)
  // become quieter rows of their own.
  for (const issue of list) {
    if (issue.critical || ['signin', 'unavailable'].includes(issue.key)) continue;
    rows.push({ key: issue.key, tone: issue.tone, icon: issue.icon, title: issue.title.replace(/\.$/, ''), subtitle: issue.text,
      account: issue.action?.kind === 'inspect' || issue.action?.kind === 'signin' ? issue.action.account : undefined,
      action: issue.action?.kind === 'models' ? 'models' : issue.action ? 'inspect' : null });
  }

  const affected = [...new Set(rows.filter((row) => row.account && (row.tone === 'bad' || row.key.startsWith('limit-'))).map((row) => row.account!.provider))];
  const effect = affected.length ? affected.map((provider) => {
    const summary = pool(snapshot, provider, showFable);
    return `${providerInfo(provider).name} is serving on ${summary.ready.length} of ${plural(summary.regular.length, 'regular account')}.`;
  }).join(' ') : null;

  return { critical, rows, effect, heldOut: held, count: critical.length + rows.filter((row) => row.tone === 'bad' || row.key.startsWith('limit-')).length };
}
