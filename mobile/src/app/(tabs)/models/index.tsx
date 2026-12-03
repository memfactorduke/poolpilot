import { Stack } from 'expo-router';
import { useMemo, useRef, useState } from 'react';
import { RefreshControl, ScrollView, StyleSheet, Switch, Text, View } from 'react-native';
import SegmentedControl from '@/components/segmented';

import { ConnectionLine } from '@/components/pool';
import { Card, EmptyState, Pill, ProviderGlyph, SectionFooter, SectionHeader, Separator, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import { canServeUltrafast, hasFastTier, modelAvailability, providerInfo, providers, ultrafastAccounts } from '@/lib/model';
import { system, usePalette } from '@/lib/theme';
import type { CatalogModel } from '@/lib/types';

const FILTERS = ['All', 'On', 'Off'] as const;

export default function ModelsScreen() {
  const hub = useHub();
  const { snapshot, pending, showFable, refreshNow, writable } = hub;
  const palette = usePalette();
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>('All');
  const [search, setSearch] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  // A model switched under the On or Off filter stays listed until the filter changes, so a row never vanishes
  // from under the finger.
  const kept = useRef(new Set<string>());

  const groups = useMemo(() => {
    const names = [...new Set([...providers(snapshot), ...Object.keys(snapshot?.models ?? {})])]
      .filter((provider) => (snapshot?.models?.[provider] ?? []).length);
    const term = search.trim().toLowerCase();
    return names.map((provider) => {
      const models = (snapshot?.models?.[provider] ?? []).filter((model) => {
        const id = model.slug ?? model.id;
        const key = `${provider}/${id}`;
        if (filter === 'On' && !model.enabled && !kept.current.has(key)) return false;
        if (filter === 'Off' && model.enabled && !kept.current.has(key)) return false;
        if (term && ![id, model.display_name ?? ''].join(' ').toLowerCase().includes(term)) return false;
        return true;
      });
      return { provider, models, total: snapshot?.models?.[provider]?.length ?? 0, on: (snapshot?.models?.[provider] ?? []).filter((m) => m.enabled).length };
    });
  }, [snapshot, filter, search]);

  const policy = snapshot?.speed_policy;
  const fallbackOn = policy?.ultrafast_fallback !== false;
  const shown = groups.reduce((sum, group) => sum + group.models.length, 0);

  const toggle = (provider: string, model: CatalogModel, value: boolean) => {
    const id = model.slug ?? model.id;
    kept.current.add(`${provider}/${id}`);
    hub.setModel(provider, id, model.display_name || id, value);
  };

  return (
    <>
      <Stack.Screen options={{
        headerSearchBarOptions: { placeholder: 'Search models', onChangeText: (event) => setSearch(event.nativeEvent.text), hideWhenScrolling: false },
      }} />
      <ScrollView contentInsetAdjustmentBehavior="automatic" style={{ backgroundColor: system.background }} contentContainerStyle={{ paddingBottom: 40 }}
        keyboardDismissMode="on-drag" testID="models-scroll"
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={async () => { setRefreshing(true); try { await refreshNow(); } finally { setRefreshing(false); } }} />}>
        <ConnectionLine problemsOnly />
        <View style={{ marginHorizontal: 16, marginTop: 8 }}>
          <SegmentedControl values={[...FILTERS]} selectedIndex={FILTERS.indexOf(filter)}
            onChange={(index) => { kept.current.clear(); setFilter(FILTERS[index]); }} testID="models-filter" />
        </View>
        <Text style={[type.footnote, { paddingHorizontal: 20, marginTop: 12, lineHeight: 18 }]}>
          A model that’s off disappears from every device’s model picker. Codex desktop picks up changes within about five minutes.
        </Text>
        {!snapshot ? null : !shown ? (
          <EmptyState symbol="magnifyingglass" title={search ? 'No matching models' : filter === 'Off' ? 'Every model is on' : 'No models'}
            text={search ? `Nothing matches “${search}”.` : undefined} />
        ) : groups.map(({ provider, models, total, on }) => {
          if (!models.length) return null;
          const seats = [...new Set((snapshot.models[provider] ?? [])
            .flatMap((model) => ultrafastAccounts(snapshot, provider, model.slug ?? model.id).map((account) => account.label)))];
          return (
            <View key={provider}>
              <SectionHeader title={providerInfo(provider).name} trailing={<Text style={[type.footnote, { marginBottom: 2 }]}>{on} of {total} on</Text>} />
              <Card>
                {models.map((model, index) => {
                  const id = model.slug ?? model.id;
                  const key = `model:${provider}/${id}`;
                  const availability = modelAvailability(snapshot, provider, id, showFable);
                  const entitled = ultrafastAccounts(snapshot, provider, id);
                  const served = entitled.some((account) => canServeUltrafast(account, showFable));
                  const value = pending[key] ? pending[key] === 'on' : model.enabled;
                  return (
                    <View key={id}>
                      {index ? <Separator inset={16} /> : null}
                      <View style={styles.row} testID={`model-${id}`}>
                        <View style={{ flex: 1, minWidth: 0, gap: 3 }}>
                          <Text style={[type.body, !value && { color: system.secondaryLabel }]} numberOfLines={1}>{model.display_name || id}</Text>
                          <Text style={styles.id} numberOfLines={1}>{id}</Text>
                          <View style={styles.tags}>
                            {value ? (
                              <Text style={[type.footnote, availability.phrase === 'None ready' && { color: palette.red }]}>{availability.phrase}</Text>
                            ) : <Text style={type.footnote}>Off on every device</Text>}
                            {hasFastTier(model) ? <Pill text="Fast" color={palette.blue} background={`${palette.blue}1F`} /> : null}
                            {entitled.length ? (
                              <Pill text={served ? 'Ultrafast' : fallbackOn ? 'Ultrafast → Fast' : 'Ultrafast rejected'} symbol="bolt.fill"
                                color={served ? palette.indigo : palette.gray} background={served ? palette.indigoSoft : palette.graySoft} />
                            ) : null}
                          </View>
                        </View>
                        <Switch value={value} onValueChange={(next) => toggle(provider, model, next)} disabled={!writable || Boolean(pending[key])}
                          trackColor={{ true: palette.brand }} accessibilityLabel={`${model.display_name || id} on every device`} testID={`switch-${id}`} />
                      </View>
                    </View>
                  );
                })}
              </Card>
              {seats.length && policy?.configured ? (
                <>
                  <Card style={{ marginTop: 12 }}>
                    <View style={styles.row}>
                      <ProviderGlyph provider={provider} size={28} />
                      <View style={{ flex: 1 }}>
                        <Text style={type.body}>Ultrafast fallback</Text>
                        <Text style={type.footnote}>When {seats.join(' and ')} can’t take it, run as Fast instead of rejecting</Text>
                      </View>
                      <Switch value={pending.fallback ? pending.fallback === 'on' : fallbackOn} disabled={!writable || !policy.editable || Boolean(pending.fallback)}
                        onValueChange={(next) => hub.setFallback(next)} trackColor={{ true: palette.brand }} accessibilityLabel="Ultrafast fallback" testID="switch-fallback" />
                    </View>
                  </Card>
                  {!policy.editable ? <SectionFooter>Set tier_policy_path in the hub config to change this.</SectionFooter> : null}
                </>
              ) : null}
            </View>
          );
        })}
      </ScrollView>
    </>
  );
}

const styles = StyleSheet.create({
  row: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, paddingVertical: 12 },
  id: { fontSize: 12, fontFamily: 'Menlo', color: system.secondaryLabel },
  tags: { flexDirection: 'row', alignItems: 'center', gap: 6, flexWrap: 'wrap', marginTop: 2 },
});
