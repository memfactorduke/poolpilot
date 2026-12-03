import { router, Stack, useLocalSearchParams } from 'expo-router';
import { SymbolView } from 'expo-symbols';
import { useCallback, useEffect, useState } from 'react';
import { ActionSheetIOS, Alert, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';

import { HeaderButton } from '@/components/header';
import { ConnectionLine, openSignIn, useTick } from '@/components/pool';
import { Button, Callout, Card, EmptyState, Pill, ProviderGlyph, QuotaBar, Row, SectionFooter, SectionHeader, Separator, StateChip, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import {
  accountState, bankedResets, capacityShare, eventTone, exhaustedWindow, fableEffect, fableRefills, fableResets, heldOut,
  historyEvent, isFable, isPaused, isTokenUpdate, percent, planName, plural, pool, providerInfo, quotaWindows, relative,
  SIGN_IN_PROVIDERS, signInSince, toDate, tokenExpiry, ultrafastDelivered, when, WINDOW_ORDER, windowTitle, type Window,
} from '@/lib/model';
import { system, usePalette } from '@/lib/theme';
import type { Account, AuthEvent } from '@/lib/types';

function QuotaWindowRow({ window, fable }: { window: Window; fable?: boolean }) {
  const palette = usePalette();
  return (
    <View style={styles.window} accessible accessibilityLabel={`${windowTitle(window.name)}: ${percent(window.left)} left${window.reset ? `, resets ${relative(window.reset)}` : ''}`}>
      <View style={styles.windowTop}>
        <Text style={type.headline}>{windowTitle(window.name)}</Text>
        <Text style={[type.headline, type.number]}>{percent(window.left)}<Text style={[type.subhead, { fontWeight: '400' }]}> left</Text></Text>
      </View>
      <QuotaBar left={window.left} height={8} color={fable ? palette.indigo : undefined} />
      <View style={styles.windowTop}>
        <Text style={type.footnote}>{window.reset ? `Resets ${relative(window.reset)}` : 'No reset reported'}</Text>
        <Text style={[type.footnote, type.number]}>{window.reset ? when(window.reset) : ''}</Text>
      </View>
    </View>
  );
}

function stateCallout(account: Account, showFable: boolean, poolDown: boolean) {
  const state = accountState(account, showFable);
  const name = providerInfo(account.provider).name;
  const canSignIn = SIGN_IN_PROVIDERS.includes(account.provider);
  const expiry = tokenExpiry(account);
  if (state === 'signin') {
    const since = signInSince(account);
    return <Callout tone="bad" symbol="key.fill" title={`Needs sign-in${since ? ` since ${when(since)}` : ''}`}
      text="The provider rejected this account’s token. The hub skips it until you sign in again." />;
  }
  if (state === 'down') {
    const cause = expiry && expiry < new Date() ? `Its access token expired ${when(expiry)}, ${relative(expiry)}.`
      : heldOut(account) ? 'The hub is holding it back so it isn’t billed for extra usage while another Claude account can answer.'
        : `The proxy says “${account.status || 'error'}”.`;
    const fix = canSignIn ? (heldOut(account) ? '' : ' If it keeps failing, sign in again.') : ' Re-add this account’s key on the hub to restore it.';
    return <Callout tone={heldOut(account) ? 'plain' : 'bad'} symbol={heldOut(account) ? 'hand.raised.fill' : 'exclamationmark.triangle.fill'}
      title={poolDown ? `${name} is down because of this account` : heldOut(account) ? 'Held out' : 'Unavailable'} text={`${cause}${fix}`} />;
  }
  if (state === 'limit') {
    const back = exhaustedWindow(account, showFable)!;
    return <Callout tone="warn" symbol="clock.fill" title={`${windowTitle(back.name)} used up`}
      text={`Back ${back.reset ? `${relative(back.reset)}, at ${when(back.reset)}` : 'when the window resets'}. Other ${name} accounts take its requests meanwhile.${bankedResets(account) ? ' A banked reset brings it back now.' : ''}`} />;
  }
  if (state === 'reserve') {
    return <Callout tone="plain" symbol="archivebox.fill" title="Reserve account"
      text={account.provider === 'claude'
        ? 'Joins the drain queue in the last 2 days before its weekly reset and keeps its last 30% for when every regular Claude account is out.'
        : `Takes work only when every regular ${name} account is out of quota or signed out.`} />;
  }
  if (state === 'paused') {
    return <Callout tone="plain" symbol="pause.circle.fill" title="Paused"
      text={`Never takes requests, even when every other ${name} account is out. Resume puts it back${account.reserve ? ' in reserve' : ' in the pool'}.${account.requires_sign_in ? ' It also needs sign-in.' : ''}`} />;
  }
  return null;
}

export default function AccountScreen() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const hub = useHub();
  const { snapshot, showFable, pending, refreshNow, writable } = hub;
  const palette = usePalette();
  const [events, setEvents] = useState<AuthEvent[] | null | 'error'>(null);
  const [modelsOpen, setModelsOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  useTick(10000);
  const account = snapshot?.accounts.find((row) => row.id === id) ?? null;
  const canSignIn = account ? SIGN_IN_PROVIDERS.includes(account.provider) : false;

  const loadEvents = useCallback(async () => {
    if (!id) return;
    try { setEvents(await hub.history(id)); } catch { setEvents('error'); }
  }, [hub, id]);

  useEffect(() => { if (canSignIn) loadEvents(); }, [canSignIn, loadEvents, account?.auth?.last_sign_in_at]);

  if (!account) {
    return (
      <ScrollView contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }}>
        <EmptyState symbol="questionmark.circle" title="Account not found" text="It may have been removed from the hub.">
          <Button title="Back to the pool" kind="secondary" onPress={() => router.back()} />
        </EmptyState>
      </ScrollView>
    );
  }

  const state = accountState(account, showFable);
  const name = providerInfo(account.provider).name;
  const summary = pool(snapshot, account.provider, showFable);
  const windows = quotaWindows(account, showFable);
  const main = windows.filter((window) => WINDOW_ORDER.includes(window.name));
  const caps = windows.filter((window) => !WINDOW_ORDER.includes(window.name));
  const share = capacityShare(snapshot, account);
  const resets = bankedResets(account);
  const fable = fableResets(account);
  const fableUseful = fableRefills(account).length > 0;
  const paused = isPaused(account);
  const movable = !['signin', 'down'].includes(state);
  const expiry = tokenExpiry(account);
  const lastSignIn = toDate(account.auth?.last_sign_in_at);
  const catalog = snapshot?.models?.[account.provider] ?? [];
  const enabled = new Map(catalog.map((model) => [model.slug ?? model.id, model.enabled]));
  const offered = account.models ?? [];
  const onCount = offered.filter((model) => enabled.get(model)).length;
  const resetBusy = pending[`reset:${account.id}`];
  const pauseBusy = Boolean(pending[`pause:${account.id}`]);
  const reserveBusy = Boolean(pending[`reserve:${account.id}`]);
  const plan = planName(account);

  const confirmReset = () => {
    Alert.alert(`Use a banked reset on ${account.label}?`,
      `Puts its usage limits back to full now. Uses 1 of ${plural(resets!.available, 'banked reset')}; PoolPilot never buys one.`,
      [{ text: 'Cancel', style: 'cancel' }, { text: 'Use Reset', onPress: () => hub.spendReset(account, 'standard') }]);
  };
  const confirmFable = () => {
    Alert.alert(`Use a Fable reset on ${account.label}?`,
      `Uses 1 of ${plural(fable!.available, 'Fable reset')}: ${fableEffect(account)}. The weekly reset day stays the same.`,
      [{ text: 'Cancel', style: 'cancel' }, { text: 'Use Fable Reset', onPress: () => hub.spendReset(account, 'fable') }]);
  };
  const confirmPause = () => {
    if (paused) { hub.setPaused(account, false); return; }
    Alert.alert(`Pause ${account.label}?`, `It takes no requests, even when every other ${name} account is out, until you resume it.`,
      [{ text: 'Cancel', style: 'cancel' }, { text: 'Pause', style: 'destructive', onPress: () => hub.setPaused(account, true) }]);
  };
  const moreMenu = () => {
    const options: { label: string; run: () => void; destructive?: boolean }[] = [];
    if (canSignIn) options.push({ label: 'Sign In Again', run: () => openSignIn(account) });
    if (movable) options.push({ label: account.reserve ? 'Move to Regular Pool' : 'Move to Reserve', run: () => hub.setReserve(account, !account.reserve) });
    options.push({ label: paused ? 'Resume' : 'Pause…', run: confirmPause, destructive: !paused });
    options.push({ label: 'Read All Accounts Now', run: () => refreshNow() });
    ActionSheetIOS.showActionSheetWithOptions({
      title: account.label, options: [...options.map((option) => option.label), 'Cancel'], cancelButtonIndex: options.length,
      destructiveButtonIndex: options.findIndex((option) => option.destructive),
    }, (index) => options[index]?.run());
  };

  const visibleEvents = Array.isArray(events) ? events.filter((event) => !isTokenUpdate(event)).slice(0, 5) : [];
  const toneColor = (tone: string) => (tone === 'good' ? palette.green : tone === 'bad' ? palette.red : tone === 'warn' ? palette.orange : tone === 'acc' ? palette.blue : palette.gray);

  return (
    <>
      <Stack.Screen options={{
        title: account.label,
        headerRight: () => <HeaderButton symbol="ellipsis" label="More actions" onPress={moreMenu} disabled={!writable} testID="account-more" />,
      }} />
      <ScrollView contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }} contentContainerStyle={{ paddingBottom: 48 }}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={async () => { setRefreshing(true); try { await refreshNow(); await loadEvents(); } finally { setRefreshing(false); } }} />}
        testID="account-scroll">
        <ConnectionLine problemsOnly />
        <View style={styles.hero}>
          <ProviderGlyph provider={account.provider} size={52} />
          <Text style={[type.title2, { textAlign: 'center', marginTop: 12 }]} numberOfLines={2} accessibilityRole="header">{account.label}</Text>
          <View style={styles.heroChips}>
            <StateChip state={state} />
            {account.ultrafast ? (
              <Pill text={ultrafastDelivered(account) ? 'Ultrafast' : 'Ultrafast not delivered'} symbol="bolt.fill"
                color={ultrafastDelivered(account) ? palette.indigo : palette.gray} background={ultrafastDelivered(account) ? palette.indigoSoft : palette.graySoft} />
            ) : null}
          </View>
          <Text style={[type.subhead, { textAlign: 'center', marginTop: 8 }]}>
            {name} · {plan ? `${plan} plan` : 'Plan unknown'}
            {paused ? ', not counted while paused' : account.reserve ? ', not counted while in reserve'
              : share !== null ? `, ${percent(share)} of the pool’s capacity` : ''}
          </Text>
        </View>

        {(() => {
          const callout = stateCallout(account, showFable, summary.level === 'down');
          return callout ? <View style={{ marginHorizontal: 16, marginTop: 4 }}>{callout}</View> : null;
        })()}

        {/* The one action this state calls for, up front. */}
        <View style={{ marginHorizontal: 16, marginTop: 14, gap: 10 }}>
          {canSignIn && ['signin', 'down'].includes(state) && !heldOut(account) ? (
            <Button title="Sign In Again" symbol="key.fill" disabled={!writable} onPress={() => openSignIn(account)} testID="primary-signin" />
          ) : null}
          {state === 'limit' && resets ? (
            <Button title={`Use Banked Reset (${resets.available})`} symbol="arrow.counterclockwise" busy={resetBusy === 'standard'}
              disabled={!writable || Boolean(resetBusy)} onPress={confirmReset} testID="primary-reset" />
          ) : null}
          {state === 'paused' ? <Button title="Resume" symbol="play.fill" busy={pauseBusy} disabled={!writable} onPress={confirmPause} testID="primary-resume" /> : null}
        </View>

        <SectionHeader title="Quota" />
        <Card style={{ paddingVertical: 4 }}>
          {state === 'signin' ? (
            <Text style={[type.subhead, { padding: 16 }]}>Quota is unknown until you sign in again.</Text>
          ) : windows.length ? (
            [...main, ...caps].map((window, index) => (
              <View key={window.name}>
                {index ? <Separator /> : null}
                <QuotaWindowRow window={window} fable={isFable(window.name)} />
              </View>
            ))
          ) : (
            <Text style={[type.subhead, { padding: 16 }]}>The provider hasn’t reported quota for this account.</Text>
          )}
        </Card>
        {caps.some((window) => isFable(window.name)) ? (
          <SectionFooter>A spent Fable limit stops only Fable; the account keeps serving other models.</SectionFooter>
        ) : null}

        {resets || fable || canSignIn || movable ? (
          <>
            <SectionHeader title="Actions" />
            <Card>
              {resets ? (
                <Row title={`Use Banked Reset`} subtitle={`${plural(resets.available, 'reset')} banked${toDate(resets.next_expiry) ? ` · next expires ${when(toDate(resets.next_expiry))}` : ''}`}
                  leading={<SymbolView name="arrow.counterclockwise.circle.fill" size={26} tintColor={palette.blue} />}
                  onPress={confirmReset} busy={resetBusy === 'standard'} disabled={!writable || Boolean(resetBusy) || state === 'signin' || paused}
                  testID="action-reset" accessibilityHint="Asks before spending a reset" />
              ) : null}
              {fable && showFable ? (
                <>
                  {resets ? <Separator inset={56} /> : null}
                  <Row title="Use Fable Reset" subtitle={fableUseful ? `${plural(fable.available, 'reset')} · ${fableEffect(account)}` : fableEffect(account)}
                    numberOfLines={1}
                    leading={<SymbolView name="sparkles" size={24} tintColor={palette.indigo} />}
                    onPress={confirmFable} busy={resetBusy === 'fable'} disabled={!writable || !fableUseful || Boolean(resetBusy) || state === 'signin' || paused}
                    testID="action-fable-reset" />
                </>
              ) : null}
              {canSignIn ? (
                <>
                  {resets || (fable && showFable) ? <Separator inset={56} /> : null}
                  <Row title="Sign In Again" subtitle="Refresh this account’s sign-in on the hub"
                    leading={<SymbolView name="key.fill" size={22} tintColor={palette.brand} />} disabled={!writable} onPress={() => openSignIn(account)} testID="action-signin" />
                </>
              ) : null}
              {movable ? (
                <>
                  <Separator inset={56} />
                  <Row title={account.reserve ? 'Move to Regular Pool' : 'Move to Reserve'}
                    subtitle={account.reserve ? 'Takes work in turn with the other regular accounts'
                      : account.provider === 'claude' ? 'Joins in its last 2 days before the weekly reset, or when regular accounts run out'
                        : 'Only takes work when regular accounts run out'}
                    leading={<SymbolView name={account.reserve ? 'tray.and.arrow.up.fill' : 'archivebox.fill'} size={22} tintColor={palette.indigo} />}
                    disabled={!writable} onPress={() => hub.setReserve(account, !account.reserve)} busy={reserveBusy} testID="action-reserve" />
                </>
              ) : null}
              <Separator inset={56} />
              <Row title={paused ? 'Resume' : 'Pause'} destructive={!paused}
                subtitle={paused ? 'Put it back in rotation' : 'Stop sending it any requests'}
                leading={<SymbolView name={paused ? 'play.circle.fill' : 'pause.circle.fill'} size={26} tintColor={paused ? palette.green : palette.red} />}
                disabled={!writable} onPress={confirmPause} busy={pauseBusy} testID="action-pause" />
            </Card>
          </>
        ) : null}

        <SectionHeader title="Details" />
        <Card>
          {account.drain ? <><Row title="Drain order" value={account.drain.note} /><Separator /></> : null}
          {canSignIn ? <><Row title="Last sign-in" value={lastSignIn ? when(lastSignIn) : 'Not recorded yet'} /><Separator /></> : null}
          <Row title="Access token"
            value={state === 'signin' ? 'Rejected by the provider' : expiry ? `${expiry < new Date() ? 'Expired' : 'Expires'} ${when(expiry)}` : 'Unknown'}
            valueStyle={(state === 'signin' || (expiry && expiry < new Date())) ? { color: system.red } : undefined} />
          {canSignIn ? <><Separator /><Row title="Sign-ins, last 30 days" value={String(account.auth?.reauth_count_30d ?? 0)} /></> : null}
          {['codex', 'claude'].includes(account.provider) ? (
            <><Separator /><Row title="Banked resets" value={resets ? `${resets.available}` : account.resets ? 'None' : 'Not read yet'} /></>
          ) : null}
          {account.provider === 'claude' && showFable ? (
            <><Separator /><Row title="Fable resets" value={fable ? `${fable.available}` : account.fable_resets ? 'None' : 'Not read yet'} /></>
          ) : null}
          {account.ultrafast_check?.checked_at ? (
            <><Separator /><Row title="Ultrafast check" value={`${Math.round(account.ultrafast_check.tok_s ?? 0)} tok/s`}
              subtitle={`Checked ${when(new Date(account.ultrafast_check.checked_at * 1000))}${ultrafastDelivered(account) ? '' : ' · OpenAI isn’t delivering Ultrafast'}`} /></>
          ) : null}
          <Separator />
          <Row title="Models" value={offered.length ? `${offered.length} offered${catalog.length ? (onCount === offered.length ? ', all on' : `, ${onCount} on`) : ''}` : 'None offered'}
            onPress={offered.length ? () => setModelsOpen((open) => !open) : undefined}
            trailing={offered.length ? <SymbolView name={modelsOpen ? 'chevron.up' : 'chevron.down'} size={13} weight="semibold" tintColor={system.tertiaryLabel as unknown as string} /> : null}
            accessibilityHint={modelsOpen ? 'Hides the model list' : 'Shows the model list'} testID="toggle-models" />
          {modelsOpen ? (
            <View style={styles.models}>
              {offered.map((model) => (
                <View key={model} style={[styles.modelChip, { backgroundColor: enabled.get(model) === false ? palette.graySoft : palette.brandSoft }]}>
                  <Text style={[styles.modelText, { color: enabled.get(model) === false ? system.secondaryLabel : palette.brand },
                    enabled.get(model) === false && { textDecorationLine: 'line-through' }]}>{model}</Text>
                </View>
              ))}
            </View>
          ) : null}
        </Card>

        {canSignIn ? (
          <>
            <SectionHeader title="Recent sign-ins" trailing={
              <Text style={[type.subhead, { color: palette.brand, marginBottom: 2 }]} accessibilityRole="link"
                onPress={() => router.navigate({ pathname: '/activity', params: { account: account.id } })} testID="view-all-signins">View all</Text>
            } />
            <Card>
              {events === null ? <Row title="Loading…" /> : events === 'error' ? (
                <Row title="Couldn’t load sign-in activity" subtitle="Tap to try again" onPress={loadEvents} />
              ) : !visibleEvents.length ? <Row title="None in the recent log" /> : visibleEvents.map((event, index) => (
                <View key={event.id}>
                  {index ? <Separator inset={36} /> : null}
                  <Row title={historyEvent(event)} value={when(toDate(event.occurred_at))}
                    leading={<View style={[styles.eventDot, { backgroundColor: toneColor(eventTone(event)) }]} />} />
                </View>
              ))}
            </Card>
          </>
        ) : null}
      </ScrollView>
    </>
  );
}

const styles = StyleSheet.create({
  hero: { alignItems: 'center', paddingHorizontal: 24, paddingTop: 8, paddingBottom: 14 },
  heroChips: { flexDirection: 'row', gap: 6, marginTop: 10, flexWrap: 'wrap', justifyContent: 'center' },
  window: { paddingHorizontal: 16, paddingVertical: 13, gap: 8 },
  windowTop: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'baseline', columnGap: 12, rowGap: 2 },
  models: { flexDirection: 'row', flexWrap: 'wrap', gap: 6, paddingHorizontal: 16, paddingBottom: 14 },
  modelChip: { paddingHorizontal: 8, paddingVertical: 4, borderRadius: 8 },
  modelText: { fontSize: 13, fontFamily: 'Menlo', fontWeight: '500' },
  eventDot: { width: 9, height: 9, borderRadius: 5, marginHorizontal: 4 },
});
