import * as Haptics from 'expo-haptics';
import { SymbolView } from 'expo-symbols';
import type { SFSymbol } from 'sf-symbols-typescript';
import { ActivityIndicator, Pressable } from 'react-native';

import { system, usePalette } from '@/lib/theme';

export const largeHeader = {
  headerLargeTitle: true,
  headerTransparent: true,
  headerLargeTitleShadowVisible: false,
  headerShadowVisible: false,
  headerLargeStyle: { backgroundColor: 'transparent' },
  headerBackButtonDisplayMode: 'minimal',
  contentStyle: { backgroundColor: system.background as unknown as string },
} as const;

export function HeaderButton({ symbol, label, onPress, busy, disabled, testID }: {
  symbol: SFSymbol; label: string; onPress: () => void; busy?: boolean; disabled?: boolean; testID?: string;
}) {
  const palette = usePalette();
  return (
    <Pressable onPress={() => { Haptics.selectionAsync().catch(() => {}); onPress(); }} disabled={busy || disabled} hitSlop={10}
      accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ disabled: Boolean(busy || disabled) }} testID={testID}
      style={({ pressed }) => ({ width: 36, height: 36, alignItems: 'center', justifyContent: 'center', opacity: disabled ? 0.35 : pressed ? 0.5 : 1 })}>
      {busy ? <ActivityIndicator /> : <SymbolView name={symbol} size={20} tintColor={palette.brand} weight="medium" />}
    </Pressable>
  );
}
