// Pieces of the Pool screen: the hub's connection line, the banners that need the owner, a card per provider pool,
// and an account row.

import { router } from 'expo-router';
import { SymbolView } from 'expo-symbols';
import { useEffect, useState } from 'react';
import { Pressable, StyleSheet, Text, useWindowDimensions, View } from 'react-native';

import { Button, Callout, Card, ProviderGlyph, SectionFooter, SectionHeader, useLargeText, QuotaBar, Ring, Separator, StateDot, type } from '@/components/ui';
import type { AttentionRow } from '@/lib/attention';
import { useHub } from '@/lib/hub';
import {
  accountsOf, accountState, bankedResets, clockTime, fableResets, heldOut, isFable, planName, plural, pool, providerInfo, quotaWindows, relative,
  returnPhrase, WINDOW_ORDER, windowTitle, type Issue,
} from '@/lib/model';
import { levelColor, stateColor, system, usePalette } from '@/lib/theme';
import type { Account, Provider, Snapshot } from '@/lib/types';

const providerWindowCache = new WeakMap<Snapshot, { true?: Map<Provider, string[]>; false?: Map<Provider, string[]> }>();

/** Precompute which main quota windows each provider reports in a single O(A) pass per snapshot. */
export function providerWindowNames(snapshot: Snapshot | null, showFable: boolean): Map<Provider, string[]> {
  if (!snapshot) return new Map();
  let entry = providerWindowCache.get(snapshot);
  if (!entry) {
    entry = {};
    providerWindowCache.set(snapshot, entry);
  }
  const key = showFable ? 'true' : 'false';
  const cached = entry[key];
  if (cached) return cached;
  const seen = new Map<Provider, Set<string>>();
  for (const row of accountsOf(snapshot)) {
    let names = seen.get(row.provider);
    if (!names) {
      names = new Set();
      seen.set(row.provider, names);
    }
    for (const window of quotaWindows(row, showFable)) {
      if (WINDOW_ORDER.includes(window.name)) names.add(window.name);
    }
  }
  const result = new Map<Provider, string[]>();
  for (const [provider, names] of seen) {
    result.set(provider, WINDOW_ORDER.filter((name) => names.has(name)));
  }
  entry[key] = result;
  return result;
}

/** Re-renders every few seconds so "updated 20 s ago" style text stays true. */
export function useTick(ms = 5000) {
  const [, setTick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setTick((tick) => tick + 1), ms);
    return () => clearInterval(timer);
  }, [ms]);
}

export function openSignIn(account: Account) {
  router.push({ pathname: '/sign-in', params: { account: account.id } });
}

export function ConnectionLine({ problemsOnly = false }: { problemsOnly?: boolean }) {
  const { connection, connectionMessage, updatedAt, loading, settling, reload, snapshot } = useHub();
  const palette = usePalette();
  useTick();
  if (connection === 'ok' || connection === 'idle') {
    if (problemsOnly) return null;
    const age = Date.now() - updatedAt;
    const proxyDown = snapshot && !snapshot.proxy_ok;
    return (
      <View style={styles.connection} accessibilityRole="text" testID="connection-line">
        <View style={[styles.liveDot, { backgroundColor: proxyDown ? palette.red : palette.green, transform: [{ translateY: -1 }] }]} />
        <Text style={type.footnote}>
          {settling ? 'Applying your change…' : loading && age > 20000 ? 'Updating…'
            : `${proxyDown ? 'Hub online, proxy down' : 'Hub online'} · ${updatedAt ? (age < 30000 ? 'updated just now' : `updated ${relative(new Date(updatedAt))}`) : 'connecting…'}`}
        </Text>
      </View>
    );
  }
  const title = connection === 'unreachable' ? 'Can’t reach the hub.' : connection === 'forbidden' ? 'The hub turned this device away.'
    : connection === 'unavailable' ? 'The hub is having trouble.' : 'Couldn’t read the hub.';
  const hint = connection === 'unreachable' ? 'Turn on Tailscale on this iPhone, then try again.'
    : connection === 'forbidden' ? 'Sign in to Tailscale with an account the hub allows.' : connectionMessage;
  const stale = `${updatedAt ? ` Showing what it reported at ${clockTime(new Date(updatedAt))}.` : ''}${problemsOnly ? ' Changes are off until it answers.' : ''}`;
  return (
    <View style={{ marginHorizontal: 16, marginTop: 4, marginBottom: problemsOnly ? 8 : 0 }}>
      <Callout tone={connection === 'unreachable' ? 'warn' : 'bad'} symbol={connection === 'unreachable' ? 'wifi.slash' : 'exclamationmark.octagon.fill'}
        title={title} text={`${hint}${stale}`} testID="connection-problem">
        <Button title="Try again" kind="card" symbol="arrow.clockwise" busy={loading} onPress={() => reload()} testID="retry-connection" />
      </Callout>
    </View>
  );
}

export function IssueBanner({ issue }: { issue: Issue }) {
  const { writable } = useHub();
  const action = issue.action;
  const multiple = (issue.accounts?.length ?? 0) > 1;
  return (
    <Callout tone={issue.tone} symbol={issue.icon === 'key' ? 'key.fill' : issue.icon === 'bolt' ? 'bolt.fill' : 'exclamationmark.triangle.fill'}
      title={issue.title} text={issue.text} testID={`issue-${issue.key}`}>
      {multiple ? (
        <View style={{ gap: 8 }}>
          {issue.accounts!.map(({ account, since }) => (
            <View key={account.id} style={styles.issueAccount}>
              <View style={{ flex: 1 }}>
                <Text style={type.headline} numberOfLines={1}>{account.label}</Text>
                <Text style={type.footnote}>{providerInfo(account.provider).name}{since ? ` · since ${relative(since)}` : ''}</Text>
              </View>
              <Button title="Sign in" kind="primary" disabled={!writable} style={{ minHeight: 38, paddingHorizontal: 14 }} onPress={() => openSignIn(account)}
                testID={`issue-signin-${account.id}`} />
            </View>
          ))}
        </View>
      ) : action?.kind === 'signin' ? (
        <Button title={`Sign in to ${action.account.label}`} symbol="key.fill" disabled={!writable} onPress={() => openSignIn(action.account)} testID={`issue-signin-${action.account.id}`} />
      ) : action?.kind === 'inspect' ? (
        <Button title={`Open ${action.account.label}`} kind="card" onPress={() => router.push(`/pool/account/${action.account.id}`)} />
      ) : action?.kind === 'models' ? (
        <Button title="Speed settings" kind="card" onPress={() => router.navigate('/models')} />
      ) : null}
    </Callout>
  );
}

export function AttentionList({ rows, effect }: { rows: AttentionRow[]; effect: string | null }) {
  const { writable } = useHub();
  const large = useLargeText();
  const palette = usePalette();
  if (!rows.length) return null;
  return (
    <>
      <SectionHeader title="Needs attention" />
      <Card>
        {rows.map((row, index) => {
          const tint = row.tone === 'bad' ? palette.red : palette.orange;
          const open = () => {
            if (row.action === 'models') router.navigate('/models');
            else if (row.account) router.push(`/pool/account/${row.account.id}`);
          };
          return (
            <View key={row.key}>
              {index ? <Separator inset={52} /> : null}
              <Pressable onPress={row.action === 'signin' || row.action === 'inspect' || row.action === 'models' ? open : undefined}
                accessibilityRole="button" accessibilityLabel={`${row.title}. ${row.subtitle}`} testID={`attention-${row.key}`}
                style={({ pressed }) => [styles.attentionRow, pressed && { backgroundColor: system.fill }]}>
                <View style={styles.attentionIcon}>
                  <SymbolView name={row.icon === 'key' ? 'key.fill' : row.icon === 'bolt' ? 'bolt.fill' : 'exclamationmark.triangle.fill'}
                    size={18} tintColor={tint} />
                </View>
                <View style={{ flex: 1, minWidth: 0 }}>
                  <Text style={type.headline}>{row.title}</Text>
                  <Text style={[type.footnote, { marginTop: 2 }]}>{row.subtitle}</Text>
                  {large && row.action === 'signin' && row.account ? (
                    <Button title="Sign In" kind="primary" disabled={!writable} style={{ marginTop: 10 }}
                      onPress={() => openSignIn(row.account!)} testID={`issue-signin-${row.account.id}`} />
                  ) : null}
                </View>
                {large && row.action === 'signin' ? null : row.action === 'signin' && row.account ? (
                  <Button title="Sign In" kind="primary" disabled={!writable} style={styles.inlineButton}
                    onPress={() => openSignIn(row.account!)} testID={`issue-signin-${row.account.id}`} />
                ) : row.action ? (
                  <SymbolView name="chevron.right" size={13} weight="semibold" tintColor={system.tertiaryLabel as unknown as string} />
                ) : null}
              </Pressable>
            </View>
          );
        })}
      </Card>
      {effect ? <SectionFooter>{effect}</SectionFooter> : null}
    </>
  );
}

export function PoolCard({ provider, heldOut: held = [] }: { provider: Provider; heldOut?: Account[] }) {
  const { snapshot, showFable } = useHub();
  const palette = usePalette();
  const summary = pool(snapshot, provider, showFable);
  const name = providerInfo(provider).name;
  const main = summary.windows.filter((window) => WINDOW_ORDER.includes(window.name));
  const headline = main.find((window) => window.name === 'Weekly') ?? main[0] ?? null;
  const others = summary.windows.filter((window) => window !== headline);
  const proxyDown = snapshot?.proxy_ok === false;
  const levelText = proxyDown ? 'Proxy down' : summary.level === 'down' ? 'Down' : summary.level === 'off' ? 'No accounts'
    : `${summary.ready.length} of ${summary.regular.length} ready`;
  const levelColor_ = proxyDown || summary.level === 'down' ? palette.red : summary.level === 'degraded' ? palette.orange : palette.green;
  const refill = headline?.next ?? summary.windows.find((window) => window.next)?.next ?? null;
  // From the accessibility text sizes up, the headline figure moves out of the ring into ordinary text, and the
  // readiness pill drops under the provider name, so nothing has to squeeze.
  const stacked = useWindowDimensions().fontScale > 1.3;
  return (
    <Card style={{ padding: 16 }}>
      <View style={[styles.poolHead, stacked && { flexWrap: 'wrap', rowGap: 8 }]}>
        <ProviderGlyph provider={provider} size={30} />
        <Text style={[type.headline, { flex: 1, minWidth: stacked ? '70%' : 0 }]}>{name}</Text>
        <View style={[styles.levelPill, { backgroundColor: `${levelColor_}22` }]}>
          <View style={[styles.liveDot, { backgroundColor: levelColor_ }]} />
          <Text style={[styles.levelText, { color: levelColor_ }]}>{levelText}</Text>
        </View>
      </View>
      {summary.windows.length ? (
        <View key={stacked ? 'stacked' : 'row'} style={[styles.poolBody, stacked && { flexDirection: 'column', alignItems: 'stretch' }]}>
          {headline ? (
            stacked ? (
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 14 }}
                accessible accessibilityLabel={`${Math.round(headline.left)}% of ${headline.name === 'Weekly' ? 'the weekly quota' : 'quota'} left across the pool`}>
                <Ring left={headline.left} size={44} stroke={6} />
                <Text style={[type.title2, type.number, { flex: 1 }]}>
                  {Math.round(headline.left)}%<Text style={[type.subhead, { fontWeight: '400' }]}> of {headline.name === 'Weekly' ? 'weekly quota' : 'quota'} left</Text>
                </Text>
              </View>
            ) : (
              <Ring left={headline.left} size={86} stroke={9}>
                <Text style={[styles.ringValue, type.number]} maxFontSizeMultiplier={1.15}>{Math.round(headline.left)}%</Text>
                <Text style={styles.ringLabel} maxFontSizeMultiplier={1.15}>{headline.name === 'Weekly' ? 'week left' : 'left'}</Text>
              </Ring>
            )
          ) : null}
          <View style={stacked ? { gap: 10 } : { flex: 1, flexShrink: 1, minWidth: 0, gap: 10 }}>
            {others.map((window) => (
              <View key={window.name} accessible accessibilityLabel={`${windowTitle(window.name)}: ${Math.round(window.left)}% left across the pool`}>
                <View style={styles.windowLine}>
                  <Text style={type.subhead} numberOfLines={1}>{isFable(window.name) ? 'Fable' : window.name === 'Session' ? '5-hour' : window.name}</Text>
                  <Text style={[type.subhead, type.number, { color: system.label, fontWeight: '600' }]}>{Math.round(window.left)}%</Text>
                </View>
                <QuotaBar left={window.left} color={isFable(window.name) ? palette.indigo : undefined} />
              </View>
            ))}
            {refill ? (
              <Text style={type.footnote} numberOfLines={stacked ? undefined : 2}>
                {refill.window.name === 'Weekly' ? 'Next weekly refill' : `Next ${refill.window.name === 'Session' ? '5-hour' : refill.window.name} refill`}: <Text style={{ color: system.label, fontWeight: '600' }}>{refill.account.label}</Text> {returnPhrase(refill.window.reset!).replace(/ (?=\d|AM|PM)/g, '\u00A0')}
              </Text>
            ) : !others.length ? <Text style={type.footnote}>Every window is full.</Text> : null}
          </View>
        </View>
      ) : (
        <Text style={[type.footnote, { marginTop: 10 }]}>
          {!summary.regular.length ? 'Every account is in reserve or paused.'
            : summary.regular.every((account) => account.requires_sign_in) ? 'Sign in to see quota.' : 'This provider doesn’t report quota.'}
        </Text>
      )}
      {(() => {
        const notes = [
          summary.weighted ? 'Weighted by plan size' : summary.regular.length > 1 ? 'Plan sizes unknown, so accounts count equally' : null,
          summary.usableReserve.length ? `${plural(summary.usableReserve.length, 'reserve')} standing by` : null,
          summary.paused.length ? `${summary.paused.length} paused` : null,
          (() => {
            const banked = summary.all.reduce((sum, account) => sum + (bankedResets(account)?.available ?? 0), 0);
            return banked ? `${plural(banked, 'banked reset')} available` : null;
          })(),
          held.length ? `${held.map((account) => account.label).join(' and ')} held out to avoid extra charges` : null,
        ].filter(Boolean);
        return notes.length && summary.windows.length ? <Text style={[type.caption, { marginTop: 12 }]}>{notes.join(' · ')}</Text> : null;
      })()}
    </Card>
  );
}

export function AccountRow({ account, last, windowNames }: { account: Account; last?: boolean; windowNames?: string[] }) {
  const { snapshot, showFable, pending } = useHub();
  const palette = usePalette();
  const state = accountState(account, showFable);
  const windows = quotaWindows(account, showFable);
  const main = windows.filter((window) => WINDOW_ORDER.includes(window.name));
  const resets = bankedResets(account);
  const fable = showFable ? fableResets(account) : null;
  const plan = planName(account);
  const busy = Object.keys(pending).some((key) => key.endsWith(`:${account.id}`));
  const status = state === 'limit' ? (() => {
    const out = main.find((window) => window.left <= 0);
    return out?.reset ? `Back ${returnPhrase(out.reset)}` : 'At its limit';
  })() : state === 'signin' ? 'Needs sign-in' : state === 'down' ? (heldOut(account) ? 'Held out to avoid extra charges' : 'Unavailable')
    : state === 'paused' ? 'Paused' : state === 'reserve' ? 'Reserve' : 'Ready';
  const statusColor = ['limit', 'signin'].includes(state) || (state === 'down' && !heldOut(account)) ? stateColor(state, palette) : undefined;
  const extras = [
    plan || null,
    resets ? plural(resets.available, 'reset') : null,
    fable ? plural(fable.available, 'Fable reset') : null,
  ].filter(Boolean) as string[];
  // Every row of a provider lays out the same columns (the main windows any of its accounts report), so bars line up
  // and compare down the list.
  const names = windowNames ?? providerWindowNames(snapshot, showFable).get(account.provider) ?? [];
  const columns = names.map((name) => main.find((window) => window.name === name) ?? null);
  const showBars = main.length > 0 && state !== 'signin';
  return (
    <>
      <Pressable onPress={() => router.push(`/pool/account/${account.id}`)} testID={`account-${account.id}`}
        accessibilityRole="button" accessibilityHint="Opens the account"
        accessibilityLabel={[account.label, status, account.ultrafast ? 'Ultrafast' : null, ...extras,
          ...main.map((window) => `${window.name === 'Session' ? '5-hour' : 'weekly'} ${Math.round(window.left)}% left`)].filter(Boolean).join(', ')}
        style={({ pressed }) => [styles.accountRow, pressed && { backgroundColor: system.fill }]}>
        <View style={styles.accountTop}>
          <StateDot state={state} size={10} held={state === 'down' && heldOut(account)} />
          <Text style={[type.headline, { flexShrink: 1 }]} numberOfLines={2}>{account.label}</Text>
          <View style={{ flex: 1 }} />
          {busy ? <Text style={type.caption}>Saving…</Text> : null}
          <SymbolView name="chevron.right" size={13} weight="semibold" tintColor={system.tertiaryLabel as unknown as string} />
        </View>
        <Text style={[type.footnote, styles.indent]} numberOfLines={2}>
          <Text style={statusColor ? { color: statusColor, fontWeight: '600' } : { color: system.label as unknown as string }}>{status}</Text>
          {account.ultrafast ? <Text style={{ color: palette.indigo, fontWeight: '600' }}>{' · Ultrafast'}</Text> : null}
          {extras.length ? ` · ${extras.join(' · ')}` : ''}
        </Text>
        {showBars ? (
          <View style={[styles.miniBars, styles.indent]}>
            {columns.map((window, index) => (
              <View key={index} style={{ flex: 1, gap: 4 }}>
                {window ? (
                  <>
                    <QuotaBar left={window.left} height={5} color={state === 'paused' ? palette.gray : undefined} />
                    <Text style={[type.caption, type.number]}>{window.name === 'Session' ? '5-hour' : 'Week'} · {Math.round(window.left)}% left</Text>
                  </>
                ) : null}
              </View>
            ))}
          </View>
        ) : null}
      </Pressable>
      {last ? null : <Separator inset={38} />}
    </>
  );
}

export function lowestLeftColor(left: number, palette: ReturnType<typeof usePalette>) {
  return levelColor(left, palette);
}

const styles = StyleSheet.create({
  connection: { flexDirection: 'row', alignItems: 'baseline', gap: 7, paddingHorizontal: 20, paddingTop: 2, paddingBottom: 4 },
  liveDot: { width: 7, height: 7, borderRadius: 4 },
  issueAccount: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  attentionRow: { flexDirection: 'row', alignItems: 'center', gap: 10, paddingHorizontal: 16, paddingVertical: 12 },
  attentionIcon: { width: 26, alignItems: 'center' },
  inlineButton: { minHeight: 34, paddingHorizontal: 14, paddingVertical: 6, borderRadius: 999 },
  poolHead: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  levelPill: { flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 9, paddingVertical: 4, borderRadius: 999 },
  levelText: { fontSize: 13, fontWeight: '600' },
  poolBody: { flexDirection: 'row', alignItems: 'center', gap: 18, marginTop: 16 },
  ringValue: { fontSize: 22, fontWeight: '700', color: system.label, letterSpacing: -0.5 },
  ringLabel: { fontSize: 11, color: system.secondaryLabel, marginTop: 0 },
  windowLine: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-between', columnGap: 8, marginBottom: 5 },
  accountRow: { paddingHorizontal: 16, paddingVertical: 12, gap: 4 },
  accountTop: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  indent: { marginLeft: 22 },
  miniBars: { flexDirection: 'row', gap: 16, marginTop: 6 },
});
