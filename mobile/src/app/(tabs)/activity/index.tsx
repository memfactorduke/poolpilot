import { router, Stack, useFocusEffect, useLocalSearchParams } from 'expo-router';
import { SymbolView } from 'expo-symbols';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ActionSheetIOS, ActivityIndicator, Pressable, RefreshControl, SectionList, StyleSheet, Switch, Text, View } from 'react-native';

import { HeaderButton } from '@/components/header';
import { ConnectionLine } from '@/components/pool';
import { Card, EmptyState, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import {
  clockTime, eventTone, historyEvent, isTokenUpdate, providerInfo, signOutLines, SIGN_IN_PROVIDERS, sortAccounts, SOURCES, toDate,
} from '@/lib/model';
import { system, usePalette } from '@/lib/theme';
import type { AuthEvent } from '@/lib/types';

const PAGE = 50;
const MAX_EVENTS = 200;

function dayTitle(date: Date) {
  const today = new Date();
  const yesterday = new Date(Date.now() - 86400000);
  if (date.toDateString() === today.toDateString()) return 'Today';
  if (date.toDateString() === yesterday.toDateString()) return 'Yesterday';
  return date.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric' });
}

export default function SignInsScreen() {
  const params = useLocalSearchParams<{ account?: string }>();
  const hub = useHub();
  const { snapshot } = hub;
  const palette = usePalette();
  const [account, setAccount] = useState(params.account ?? '');
  const [showTokens, setShowTokens] = useState(false);
  const [events, setEvents] = useState<AuthEvent[]>([]);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [more, setMore] = useState(true);
  const [capped, setCapped] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const request = useRef(0);
  const eventsRef = useRef<AuthEvent[]>([]);

  useEffect(() => { if (params.account !== undefined) setAccount(params.account); }, [params.account]);

  const load = useCallback(async (append: boolean) => {
    if (append && eventsRef.current.length >= MAX_EVENTS) {
      setMore(false);
      setCapped(true);
      return;
    }
    const generation = append ? request.current : ++request.current;
    if (append) setLoadingMore(true);
    try {
      const before = append ? eventsRef.current[eventsRef.current.length - 1]?.id ?? 0 : 0;
      const batch = await hub.history(account, before);
      if (generation !== request.current) return;
      const combined = append ? [...eventsRef.current, ...batch] : batch;
      const next = combined.length > MAX_EVENTS ? combined.slice(0, MAX_EVENTS) : combined;
      const hitCap = next.length >= MAX_EVENTS && (combined.length > MAX_EVENTS || batch.length >= PAGE);
      eventsRef.current = next;
      setEvents(next);
      setCapped(hitCap);
      setMore(batch.length >= PAGE && !hitCap);
      setState('ready');
    } catch {
      if (generation !== request.current) return;
      if (!append) setState('error');
    } finally {
      setLoadingMore(false);
    }
  }, [account, hub]);

  // Re-read from the top whenever the account filter changes.
  useEffect(() => {
    setState('loading');
    eventsRef.current = [];
    setEvents([]);
    setCapped(false);
  }, [account]);

  // Coming back to the tab, or the hub finishing a sign-in, re-reads the newest page so recent events show at once.
  const lastSignIn = useMemo(() => Math.max(0, ...(snapshot?.accounts ?? []).map((row) => Number(row.auth?.last_sign_in_at ?? 0))), [snapshot]);
  const accountCount = snapshot?.accounts.length ?? 0;
  // Every visit re-reads the newest page (tabs can be mounted long before they're first shown), and so does a
  // finished sign-in while the tab is open.
  const mounted = useRef(false);
  useFocusEffect(useCallback(() => {
    load(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [account]));
  useEffect(() => {
    if (mounted.current) load(false);
    mounted.current = true;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastSignIn, accountCount]);

  const accounts = useMemo(() => sortAccounts((snapshot?.accounts ?? []).filter((row) => SIGN_IN_PROVIDERS.includes(row.provider))), [snapshot]);
  const selected = accounts.find((row) => row.id === account) ?? null;
  const visible = useMemo(
    () => (showTokens ? events : events.filter((event) => !isTokenUpdate(event))),
    [events, showTokens],
  );
  const hiddenCount = events.length - visible.length;
  const sections = useMemo(() => {
    const byDay = new Map<string, { title: string; data: AuthEvent[] }>();
    for (const event of [...visible].sort((a, b) => b.occurred_at - a.occurred_at)) {
      const date = toDate(event.occurred_at)!;
      const key = date.toDateString();
      if (!byDay.has(key)) byDay.set(key, { title: dayTitle(date), data: [] });
      byDay.get(key)!.data.push(event);
    }
    return [...byDay.values()];
  }, [visible]);

  const chooseAccount = () => {
    const options = ['All accounts', ...accounts.map((row) => `${row.label} (${providerInfo(row.provider).name})`)];
    ActionSheetIOS.showActionSheetWithOptions({ title: 'Show sign-ins for', options: [...options, 'Cancel'], cancelButtonIndex: options.length },
      (index) => { if (index < options.length) setAccount(index === 0 ? '' : accounts[index - 1].id); });
  };

  const toneColor = (tone: string) => (tone === 'good' ? palette.green : tone === 'bad' ? palette.red : tone === 'warn' ? palette.orange : tone === 'acc' ? palette.blue : palette.gray);

  const header = (
    <View style={{ paddingTop: 6 }}>
      <ConnectionLine problemsOnly />
      <Card>
        <Pressable onPress={chooseAccount} style={({ pressed }) => [styles.filterRow, pressed && { backgroundColor: system.fill }]}
          accessibilityRole="button" accessibilityLabel={`Account: ${selected?.label ?? 'All accounts'}`} accessibilityHint="Chooses which account to show" testID="history-account">
          <Text style={[type.body, { flexGrow: 1 }]}>Account</Text>
          <Text style={[type.body, { color: system.secondaryLabel, textAlign: 'right', flexShrink: 1 }]}>{selected?.label ?? 'All accounts'}</Text>
          <SymbolView name="chevron.up.chevron.down" size={13} tintColor={system.tertiaryLabel as unknown as string} />
        </Pressable>
        <View style={[styles.filterRow, { borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: system.separator as unknown as string }]}>
          <View style={{ flex: 1 }}>
            <Text style={type.body}>Routine token updates</Text>
            <Text style={type.footnote}>{showTokens ? 'Shown' : hiddenCount ? `${hiddenCount.toLocaleString()} hidden` : 'Hidden'}</Text>
          </View>
          <Switch value={showTokens} onValueChange={setShowTokens} trackColor={{ true: palette.brand }} accessibilityLabel="Show routine token updates" testID="history-tokens" />
        </View>
      </Card>
    </View>
  );

  return (
    <>
      <Stack.Screen options={{
        headerRight: account ? () => <HeaderButton symbol="xmark.circle" label="Show all accounts" onPress={() => { setAccount(''); router.setParams({ account: '' }); }} /> : undefined,
      }} />
      <SectionList
        contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }} contentContainerStyle={{ paddingBottom: 40 }}
        sections={sections} keyExtractor={(event) => String(event.id)} stickySectionHeadersEnabled={false} testID="history-list"
        ListHeaderComponent={header}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={async () => { setRefreshing(true); try { await load(false); } finally { setRefreshing(false); } }} />}
        renderSectionHeader={({ section }) => <Text style={styles.day} accessibilityRole="header">{section.title}</Text>}
        renderItem={({ item, index, section }) => {
          const tone = eventTone(item);
          const lines = signOutLines(item);
          const first = index === 0;
          const last = index === section.data.length - 1;
          const source = item.source ? SOURCES[item.source] ?? item.source : null;
          return (
            <View style={[styles.event, first && styles.eventFirst, last && styles.eventLast]}>
              <View style={styles.rail}>
                <View style={[styles.dot, { backgroundColor: toneColor(tone) }]} />
                {!last ? <View style={styles.line} /> : null}
              </View>
              <View style={{ flex: 1, paddingBottom: last ? 0 : 14 }}>
                <View style={styles.eventTop}>
                  <Text style={[type.headline, { flex: 1, minWidth: '60%' }]}>{historyEvent(item)}</Text>
                  <Text style={[type.footnote, type.number]}>{clockTime(toDate(item.occurred_at)!)}</Text>
                </View>
                <Text style={type.subhead}>
                  {item.label || 'New account'} · {providerInfo(item.provider).name}{source ? ` · ${source}` : ''}
                </Text>
                {lines.map((line) => <Text key={line} style={[type.footnote, { marginTop: 4, lineHeight: 18 }]}>{line}</Text>)}
              </View>
            </View>
          );
        }}
        ListEmptyComponent={state === 'loading' ? <ActivityIndicator style={{ marginTop: 40 }} />
          : state === 'error' ? <EmptyState symbol="exclamationmark.icloud" title="Couldn’t load sign-ins" text="Pull down to try again." />
            : <EmptyState symbol="clock" title="No sign-in events" text={hiddenCount ? 'Only routine token updates so far. Turn them on above to see them.' : 'Sign-ins, sign-outs and expired tokens show up here.'} />}
        onEndReachedThreshold={0.4}
        onEndReached={() => { if (state === 'ready' && more && !loadingMore && events.length) load(true); }}
        ListFooterComponent={loadingMore ? <ActivityIndicator style={{ marginVertical: 20 }} />
          : state === 'ready' && events.length && !more ? <Text style={[type.footnote, { textAlign: 'center', marginTop: 20 }]}>
            {capped ? `Showing the latest ${MAX_EVENTS} events.`
              : snapshot?.auth_tracking_started_at ? `Tracking started ${toDate(snapshot.auth_tracking_started_at)!.toLocaleDateString([], { month: 'long', day: 'numeric' })}.` : 'That’s everything.'}
          </Text> : undefined}
      />
    </>
  );
}

const styles = StyleSheet.create({
  filterRow: { flexDirection: 'row', flexWrap: 'wrap', columnGap: 12, alignItems: 'center', gap: 10, minHeight: 50, paddingHorizontal: 16, paddingVertical: 10 },
  day: { fontSize: 15, fontWeight: '600', color: system.secondaryLabel, paddingHorizontal: 20, marginTop: 24, marginBottom: 8, textTransform: 'none' },
  event: { flexDirection: 'row', gap: 12, backgroundColor: system.card, marginHorizontal: 16, paddingHorizontal: 16, paddingTop: 2 },
  eventFirst: { borderTopLeftRadius: 22, borderTopRightRadius: 22, paddingTop: 16 },
  eventLast: { borderBottomLeftRadius: 22, borderBottomRightRadius: 22, paddingBottom: 16 },
  rail: { width: 12, alignItems: 'center', paddingTop: 6 },
  dot: { width: 10, height: 10, borderRadius: 5 },
  line: { flex: 1, width: 2, borderRadius: 1, backgroundColor: system.separator, marginTop: 4 },
  eventTop: { flexDirection: 'row', flexWrap: 'wrap', columnGap: 10, alignItems: 'baseline', gap: 8 },
});
