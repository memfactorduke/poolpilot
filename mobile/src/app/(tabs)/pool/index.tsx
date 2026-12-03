import { router, Stack } from 'expo-router';
import { useMemo, useState } from 'react';
import { RefreshControl, ScrollView, Text, View } from 'react-native';
import Animated, { FadeIn } from 'react-native-reanimated';

import { HeaderButton } from '@/components/header';
import { AccountRow, ConnectionLine, IssueBanner, PoolCard } from '@/components/pool';
import { Button, Card, EmptyState, SectionHeader, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import { accountsOf, issues, providerInfo, providers, sortAccounts } from '@/lib/model';
import { system } from '@/lib/theme';

export default function PoolScreen() {
  const { snapshot, stats, showFable, refreshNow, connection, writable } = useHub();
  const [refreshing, setRefreshing] = useState(false);
  const list = useMemo(() => issues(snapshot, stats, showFable), [snapshot, stats, showFable]);
  // Critical problems lead the screen. Below them, sign-in and unavailable accounts each get one banner; the
  // quieter Ultrafast notes sit with the pool they concern.
  const banners = list.filter((issue) => issue.critical || issue.tone === 'bad');
  const notes = list.filter((issue) => !banners.includes(issue));
  const names = providers(snapshot);

  const onRefresh = async () => {
    setRefreshing(true);
    try { await refreshNow(); } finally { setRefreshing(false); }
  };

  return (
    <>
      <Stack.Screen options={{
        headerRight: () => <HeaderButton symbol="plus" label="Add account" onPress={() => router.push('/add-account')} disabled={!writable} testID="add-account" />,
      }} />
      <ScrollView contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }}
        contentContainerStyle={{ paddingBottom: 40 }} testID="pool-scroll"
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={onRefresh} />}>
        <ConnectionLine />
        {!snapshot ? (
          connection === 'ok' || connection === 'idle' ? <EmptyState symbol="hourglass" title="Reading the hub…" /> : null
        ) : !snapshot.accounts.length ? (
          <EmptyState symbol="person.2.badge.plus" title="No accounts yet"
            text="Add a Codex or Claude account and the hub shares it with every device on your tailnet.">
            <Button title="Add Account" symbol="plus" onPress={() => router.push('/add-account')} testID="empty-add-account" />
          </EmptyState>
        ) : (
          <Animated.View entering={FadeIn.duration(220)}>
            {banners.length ? (
              <View style={{ gap: 10, marginHorizontal: 16, marginTop: 10 }}>
                {banners.map((issue) => <IssueBanner key={issue.key} issue={issue} />)}
              </View>
            ) : null}
            <SectionHeader title="Pools" />
            <View style={{ gap: 12 }}>
              {names.map((provider) => <PoolCard key={provider} provider={provider} />)}
            </View>
            {notes.length ? (
              <View style={{ gap: 10, marginHorizontal: 16, marginTop: 12 }}>
                {notes.map((issue) => <IssueBanner key={issue.key} issue={issue} />)}
              </View>
            ) : null}
            {names.map((provider) => {
              const rows = sortAccounts(accountsOf(snapshot, provider));
              return (
                <View key={provider}>
                  <SectionHeader title={`${providerInfo(provider).name} accounts`}
                    trailing={<Text style={[type.footnote, { marginBottom: 2 }]}>{rows.length}</Text>} />
                  <Card>
                    {rows.map((account, index) => <AccountRow key={account.id} account={account} last={index === rows.length - 1} />)}
                  </Card>
                </View>
              );
            })}
            <Text style={[type.footnote, { textAlign: 'center', marginTop: 22, paddingHorizontal: 32 }]}>
              Pull down to have the hub read every account again.
            </Text>
          </Animated.View>
        )}
      </ScrollView>
    </>
  );
}
