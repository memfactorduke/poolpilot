import Constants from 'expo-constants';
import { SymbolView } from 'expo-symbols';
import { Alert, RefreshControl, ScrollView, StyleSheet, Switch, Text, View } from 'react-native';
import { useState } from 'react';

import { ConnectionLine, useTick } from '@/components/pool';
import { Card, Row, SectionFooter, SectionHeader, Separator, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import { formatCount, percent, providers, relative, when } from '@/lib/model';
import { system, usePalette } from '@/lib/theme';

export default function HubScreen() {
  const hub = useHub();
  const { snapshot, stats, connection, updatedAt, showFable, settling, refreshNow, writable } = hub;
  const palette = usePalette();
  const [refreshing, setRefreshing] = useState(false);
  useTick(10000);
  const host = hub.hub?.replace(/^https?:\/\//, '') ?? '';
  const online = connection === 'ok' || connection === 'idle';
  const errorRate = stats?.requests ? (stats.errors / stats.requests) * 100 : 0;
  const hasClaude = providers(snapshot).includes('claude');

  const confirmDisconnect = () => {
    Alert.alert('Disconnect from this hub?', 'The app forgets its address and the status it saved. Nothing changes on the hub.',
      [{ text: 'Cancel', style: 'cancel' }, { text: 'Disconnect', style: 'destructive', onPress: () => hub.disconnect() }]);
  };

  return (
    <ScrollView contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }} contentContainerStyle={{ paddingBottom: 48 }}
      refreshControl={<RefreshControl refreshing={refreshing} onRefresh={async () => { setRefreshing(true); try { await refreshNow(); } finally { setRefreshing(false); } }} />}
      testID="hub-scroll">
      <ConnectionLine problemsOnly />
      <Card style={{ marginTop: 8 }}>
        <View style={styles.hubHead}>
          <View style={[styles.hubIcon, { backgroundColor: palette.brandDeep }]}>
            <SymbolView name="water.waves" size={26} tintColor="#B9F0C9" />
          </View>
          <View style={{ flex: 1, minWidth: 160 }}>
            <Text style={type.headline}>{snapshot?.hub_name || 'PoolPilot'}</Text>
            <Text style={type.footnote} selectable>{host}</Text>
          </View>
          <View style={[styles.status, { backgroundColor: online ? palette.greenSoft : palette.orangeSoft }]}>
            <View style={[styles.dot, { backgroundColor: online ? palette.green : palette.orange }]} />
            <Text style={{ fontSize: 13, fontWeight: '600', color: online ? palette.green : palette.orange }}>{online ? 'Online' : 'Offline'}</Text>
          </View>
        </View>
        <Separator />
        <Row title="Proxy" value={!snapshot ? '—' : snapshot.proxy_ok ? 'Running' : 'Unreachable'}
          valueStyle={snapshot && !snapshot.proxy_ok ? { color: system.red } : undefined} />
        <Separator />
        <Row title="Last read" value={updatedAt ? `${when(new Date(updatedAt))}` : '—'} subtitle={updatedAt ? relative(new Date(updatedAt)) : undefined} />
        {snapshot?.trace_storage_ok === false ? <><Separator /><Row title="Trace storage" value="Unavailable" valueStyle={{ color: system.orange }} /></> : null}
        <Separator />
        <Row title="Read All Accounts Now" onPress={() => refreshNow()} busy={settling} disabled={!writable} testID="refresh-now"
          accessibilityHint="Asks the hub to read every account's quota and sign-in now" />
      </Card>
      <SectionFooter>The hub also reads every account on its own every few minutes.</SectionFooter>

      {stats ? (
        <>
          <SectionHeader title="Last 24 hours" />
          <View style={styles.tiles}>
            <Tile label="Requests" value={formatCount(stats.requests)} />
            <Tile label="Error rate" value={percent(errorRate)} tone={errorRate > 2 ? palette.red : undefined} sub={`${formatCount(stats.errors)} failed`} />
            <Tile label="Ultrafast" value={formatCount(stats.ultrafast)} sub={stats.fallbacks ? `${formatCount(stats.fallbacks)} ran as Fast` : 'none ran as Fast'} tone={stats.fallbacks ? palette.orange : undefined} />
            <Tile label="Traffic" value={stats.bytes >= 1e9 ? `${(stats.bytes / 1e9).toFixed(1)} GB` : `${Math.round(stats.bytes / 1e6)} MB`} />
          </View>
        </>
      ) : null}

      {hasClaude ? (
        <>
          <SectionHeader title="Display" />
          <Card>
            <View style={styles.switchRow}>
              <View style={{ flex: 1 }}>
                <Text style={type.body}>Fable weekly limit</Text>
                <Text style={type.footnote}>Shows Claude’s separate Fable limit and Fable resets</Text>
              </View>
              <Switch value={showFable} disabled={!writable} onValueChange={(value) => hub.setShowFable(value)} trackColor={{ true: palette.brand }}
                accessibilityLabel="Show the Fable weekly limit" testID="switch-fable" />
            </View>
          </Card>
          <SectionFooter>One setting on the hub: it also changes the web dashboard and the Mac menu.</SectionFooter>
        </>
      ) : null}

      <SectionHeader title="This iPhone" />
      <Card>
        <Row title="Connected through" value={/\.ts\.net$/i.test(host.split(':')[0]) || /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(host) ? 'Tailscale' : 'Direct address'} />
        <Separator />
        <Row title="App version" value={Constants.expoConfig?.version ?? '1.0'} />
        <Separator />
        <Row title="Disconnect from Hub" destructive onPress={confirmDisconnect} testID="disconnect" />
      </Card>
      <SectionFooter>PoolPilot for iPhone manages the pool’s accounts and models. It doesn’t send prompts or hold any account’s credentials; those stay on the hub.</SectionFooter>
    </ScrollView>
  );
}

function Tile({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }) {
  return (
    <View style={styles.tile} accessible accessibilityLabel={`${label}: ${value}${sub ? `, ${sub}` : ''}`}>
      <Text style={type.footnote}>{label}</Text>
      <Text style={[styles.tileValue, type.number, tone ? { color: tone } : null]} numberOfLines={1} adjustsFontSizeToFit>{value}</Text>
      {sub ? <Text style={type.caption}>{sub}</Text> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  hubHead: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', gap: 12, padding: 16 },
  hubIcon: { width: 48, height: 48, borderRadius: 13, alignItems: 'center', justifyContent: 'center' },
  status: { flexDirection: 'row', alignItems: 'center', gap: 6, paddingHorizontal: 9, paddingVertical: 4, borderRadius: 999 },
  dot: { width: 7, height: 7, borderRadius: 4 },
  tiles: { flexDirection: 'row', flexWrap: 'wrap', gap: 10, marginHorizontal: 16 },
  tile: { flexBasis: '47%', flexGrow: 1, backgroundColor: system.card, borderRadius: 20, padding: 14, gap: 3, borderCurve: 'continuous' },
  tileValue: { fontSize: 26, fontWeight: '700', color: system.label, letterSpacing: -0.5 },
  switchRow: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, paddingVertical: 12 },
});
