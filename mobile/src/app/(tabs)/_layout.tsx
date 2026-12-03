import { NativeTabs } from 'expo-router/native-tabs';
import { useMemo } from 'react';

import { useHub } from '@/lib/hub';
import { issues } from '@/lib/model';
import { usePalette } from '@/lib/theme';

export default function TabsLayout() {
  const { snapshot, stats, showFable } = useHub();
  const palette = usePalette();
  const urgent = useMemo(() => issues(snapshot, stats, showFable).filter((issue) => issue.tone === 'bad').length, [snapshot, stats, showFable]);
  return (
    <NativeTabs tintColor={palette.brand} minimizeBehavior="onScrollDown">
      <NativeTabs.Trigger name="pool">
        <NativeTabs.Trigger.Label>Pool</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'square.stack.3d.up', selected: 'square.stack.3d.up.fill' }} />
        <NativeTabs.Trigger.Badge hidden={!urgent}>{String(urgent)}</NativeTabs.Trigger.Badge>
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="models">
        <NativeTabs.Trigger.Label>Models</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'cpu', selected: 'cpu.fill' }} />
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="activity">
        <NativeTabs.Trigger.Label>Sign-ins</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'clock.arrow.circlepath', selected: 'clock.arrow.circlepath' }} />
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="settings">
        <NativeTabs.Trigger.Label>Hub</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'server.rack', selected: 'server.rack' }} />
      </NativeTabs.Trigger>
    </NativeTabs>
  );
}
