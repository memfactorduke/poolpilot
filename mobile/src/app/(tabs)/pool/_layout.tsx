import { Stack } from 'expo-router';

import { largeHeader } from '@/components/header';

export default function Layout() {
  return (
    <Stack screenOptions={largeHeader}>
      <Stack.Screen name="index" options={{ title: 'Pool' }} />
      <Stack.Screen name="account/[id]" options={{ title: '', headerLargeTitle: false }} />
    </Stack>
  );
}
