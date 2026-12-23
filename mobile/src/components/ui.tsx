// The small set of building blocks every screen shares: grouped cards and rows in the iOS Settings idiom, quota bars
// and rings, state chips, and provider marks.

import * as Haptics from 'expo-haptics';
import { SymbolView } from 'expo-symbols';
import type { SFSymbol } from 'sf-symbols-typescript';
import React, { useEffect } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, useWindowDimensions, View, type StyleProp, type TextStyle, type ViewStyle } from 'react-native';
import Animated, { cubicBezier, useAnimatedProps, useSharedValue, withTiming, Easing, useReducedMotion } from 'react-native-reanimated';
import Svg, { Circle, Path } from 'react-native-svg';

import { STATE_LABEL, type AccountState } from '@/lib/model';
import { levelColor, radius, stateColor, stateSoft, system, usePalette } from '@/lib/theme';

// ---------------------------------------------------------------------------
// Type
// ---------------------------------------------------------------------------

export const type = StyleSheet.create({
  largeTitle: { fontSize: 34, fontWeight: '700', letterSpacing: 0.37, color: system.label },
  title2: { fontSize: 22, fontWeight: '700', letterSpacing: -0.26, color: system.label },
  title3: { fontSize: 20, fontWeight: '600', letterSpacing: -0.45, color: system.label },
  headline: { fontSize: 17, fontWeight: '600', letterSpacing: -0.43, color: system.label },
  body: { fontSize: 17, letterSpacing: -0.43, color: system.label },
  callout: { fontSize: 16, letterSpacing: -0.31, color: system.label },
  subhead: { fontSize: 15, letterSpacing: -0.23, color: system.secondaryLabel },
  footnote: { fontSize: 13, letterSpacing: -0.08, color: system.secondaryLabel },
  caption: { fontSize: 12, color: system.secondaryLabel },
  number: { fontVariant: ['tabular-nums'] },
});

// ---------------------------------------------------------------------------
// Provider marks: the same drawn glyphs as the web dashboard and the Mac menu.
// ---------------------------------------------------------------------------

export function ProviderGlyph({ provider, size = 30 }: { provider: string; size?: number }) {
  const palette = usePalette();
  const color = provider === 'codex' ? (palette.dark ? '#E5E5EA' : '#1C1C1E') : provider === 'claude' ? '#D97757' : palette.dark ? '#E5E5EA' : '#3A3A3C';
  const background = provider === 'codex' ? (palette.dark ? '#3A3A3C' : '#ECECEF') : provider === 'claude' ? (palette.dark ? '#3D2A22' : '#F8E9E2') : palette.dark ? '#2C2C2E' : '#E9E9EE';
  const glyph = provider === 'codex'
    ? <><Path d="M8 1.8 13.4 4.9v6.2L8 14.2 2.6 11.1V4.9z" stroke={color} strokeWidth={1.6} fill="none" strokeLinejoin="round" /><Circle cx={8} cy={8} r={1.8} fill={color} /></>
    : provider === 'claude'
      ? <Path d="M8 1.5v13M1.5 8h13M3.4 3.4l9.2 9.2M12.6 3.4l-9.2 9.2" stroke={color} strokeWidth={1.7} strokeLinecap="round" fill="none" />
      : <Path d="m3 2.5 10 11M13 2.5 3 13.5" stroke={color} strokeWidth={1.7} strokeLinecap="round" fill="none" />;
  return (
    <View style={{ width: size, height: size, borderRadius: size * 0.28, backgroundColor: background, alignItems: 'center', justifyContent: 'center' }}
      accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
      <Svg width={size * 0.58} height={size * 0.58} viewBox="0 0 16 16">{glyph}</Svg>
    </View>
  );
}

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

/** `held` marks a reserve the hub is deliberately holding out to avoid extra charges: shown as a calm grey, not an outage. */
export function StateDot({ state, size = 8, held }: { state: AccountState; size?: number; held?: boolean }) {
  const palette = usePalette();
  return <View style={{ width: size, height: size, borderRadius: size / 2, backgroundColor: held ? palette.gray : stateColor(state, palette) }} />;
}

export function StateChip({ state, small, held }: { state: AccountState; small?: boolean; held?: boolean }) {
  const palette = usePalette();
  const color = held ? palette.gray : stateColor(state, palette);
  return (
    <View style={[styles.chip, small && styles.chipSmall, { backgroundColor: held ? palette.graySoft : stateSoft(state, palette) }]}>
      <Text style={[styles.chipText, small && styles.chipTextSmall, { color }]}>{held ? 'Held out' : STATE_LABEL[state]}</Text>
    </View>
  );
}

export function Pill({ text, color, background, symbol }: { text: string; color: string; background: string; symbol?: SFSymbol }) {
  return (
    <View style={[styles.chip, styles.chipSmall, { backgroundColor: background, flexDirection: 'row', gap: 3 }]}>
      {symbol ? <SymbolView name={symbol} size={11} tintColor={color} weight="semibold" /> : null}
      <Text style={[styles.chipText, styles.chipTextSmall, { color }]} numberOfLines={1}>{text}</Text>
    </View>
  );
}

// ---------------------------------------------------------------------------
// Quota
// ---------------------------------------------------------------------------

const QUOTA_BAR_EASING = cubicBezier(0.33, 1, 0.68, 1);

export function QuotaBar({ left, height = 6, color }: { left: number; height?: number; color?: string }) {
  const palette = usePalette();
  const reduced = useReducedMotion();
  const clamped = Math.max(0, Math.min(100, left));
  return (
    <View style={{ height, borderRadius: height / 2, backgroundColor: palette.track, overflow: 'hidden' }}>
      <Animated.View
        style={{
          height,
          borderRadius: height / 2,
          backgroundColor: color ?? levelColor(left, palette),
          width: `${clamped}%`,
          transitionProperty: 'width',
          transitionDuration: reduced ? 0 : 650,
          transitionTimingFunction: QUOTA_BAR_EASING,
        }}
      />
    </View>
  );
}

const AnimatedCircle = Animated.createAnimatedComponent(Circle);

export function Ring({ left, size = 64, stroke = 7, color, children }: {
  left: number | null; size?: number; stroke?: number; color?: string; children?: React.ReactNode;
}) {
  const palette = usePalette();
  const reduced = useReducedMotion();
  const r = (size - stroke) / 2;
  const circumference = 2 * Math.PI * r;
  const progress = useSharedValue(reduced ? (left ?? 0) : 0);
  useEffect(() => {
    progress.value = reduced ? (left ?? 0) : withTiming(left ?? 0, { duration: 800, easing: Easing.out(Easing.cubic) });
  }, [left, reduced, progress]);
  const animatedProps = useAnimatedProps(() => ({
    strokeDashoffset: circumference * (1 - Math.max(0, Math.min(100, progress.value)) / 100),
  }));
  const tint = color ?? (left === null ? palette.gray : levelColor(left, palette));
  return (
    <View style={{ width: size, height: size, alignItems: 'center', justifyContent: 'center' }}>
      <Svg width={size} height={size} style={StyleSheet.absoluteFill}>
        <Circle cx={size / 2} cy={size / 2} r={r} stroke={palette.track} strokeWidth={stroke} fill="none" />
        <AnimatedCircle cx={size / 2} cy={size / 2} r={r} stroke={tint} strokeWidth={stroke} fill="none" strokeLinecap="round"
          strokeDasharray={`${circumference} ${circumference}`} animatedProps={animatedProps}
          transform={`rotate(-90 ${size / 2} ${size / 2})`} />
      </Svg>
      {children}
    </View>
  );
}

// ---------------------------------------------------------------------------
// Grouped lists
// ---------------------------------------------------------------------------

export function SectionHeader({ title, trailing, style }: { title: string; trailing?: React.ReactNode; style?: StyleProp<ViewStyle> }) {
  return (
    <View style={[styles.sectionHeader, style]}>
      <Text style={[styles.sectionTitle, { flexShrink: 1 }]} accessibilityRole="header">{title}</Text>
      {trailing}
    </View>
  );
}

export function SectionFooter({ children }: { children: React.ReactNode }) {
  return <Text style={styles.sectionFooter}>{children}</Text>;
}

export function Card({ children, style }: { children: React.ReactNode; style?: StyleProp<ViewStyle> }) {
  return <View style={[styles.card, style]}>{children}</View>;
}

export function Separator({ inset = 16 }: { inset?: number }) {
  return <View style={{ height: StyleSheet.hairlineWidth, backgroundColor: system.separator, marginLeft: inset }} />;
}

export function Row({ title, subtitle, value, valueStyle, leading, trailing, onPress, chevron, destructive, disabled, busy, testID, accessibilityLabel, accessibilityHint, numberOfLines, stacked }: {
  title: string; subtitle?: string | null; value?: string | null; valueStyle?: StyleProp<TextStyle>; leading?: React.ReactNode; trailing?: React.ReactNode;
  onPress?: () => void; chevron?: boolean; destructive?: boolean; disabled?: boolean; busy?: boolean; testID?: string;
  accessibilityLabel?: string; accessibilityHint?: string; numberOfLines?: number; stacked?: boolean;
}) {
  const palette = usePalette();
  const large = useLargeText();
  // The value trails its title and both wrap; a row asks for `stacked` when its value is a sentence, and at the
  // accessibility text sizes every value sits under its title, so nothing is ever cut short.
  const stackValue = Boolean(value) && (stacked || large);
  const titleColor = disabled ? system.tertiaryLabel : destructive ? palette.red : onPress && !chevron && !trailing ? palette.brand : undefined;
  const content = (
    <>
      {leading ? <View style={styles.rowLeading}>{leading}</View> : null}
      <View style={styles.rowMain}>
        <Text style={[type.body, titleColor ? { color: titleColor } : null]} numberOfLines={numberOfLines}>{title}</Text>
        {subtitle ? <Text style={[type.footnote, { marginTop: 2 }]}>{subtitle}</Text> : null}
        {value && stackValue ? <Text style={[type.subhead, { marginTop: 2, color: system.secondaryLabel }, valueStyle]}>{value}</Text> : null}
      </View>
      {value && !stackValue ? <Text style={[type.body, { color: system.secondaryLabel, flexShrink: 1, maxWidth: '55%', textAlign: 'right' }, valueStyle]}>{value}</Text> : null}
      {busy ? <ActivityIndicator style={{ marginLeft: 8 }} /> : trailing}
      {chevron ? <SymbolView name="chevron.right" size={13} weight="semibold" tintColor={system.tertiaryLabel as unknown as string} style={{ marginLeft: 8 }} /> : null}
    </>
  );
  if (!onPress) {
    return <View style={styles.row} testID={testID} accessible accessibilityLabel={accessibilityLabel ?? [title, subtitle, value].filter(Boolean).join(', ')}>{content}</View>;
  }
  return (
    <Pressable onPress={onPress} disabled={disabled || busy} testID={testID} accessibilityRole="button"
      accessibilityLabel={accessibilityLabel ?? [title, subtitle, value].filter(Boolean).join(', ')} accessibilityHint={accessibilityHint}
      accessibilityState={{ disabled: Boolean(disabled || busy), busy: Boolean(busy) }}
      style={({ pressed }) => [styles.row, pressed && { backgroundColor: system.fill }]}>
      {content}
    </Pressable>
  );
}

// ---------------------------------------------------------------------------
// Buttons
// ---------------------------------------------------------------------------

export function Button({ title, onPress, symbol, kind = 'primary', busy, disabled, testID, accessibilityHint, style, color }: {
  title: string; onPress: () => void; symbol?: SFSymbol; kind?: 'primary' | 'secondary' | 'card' | 'plain' | 'destructive';
  busy?: boolean; disabled?: boolean; testID?: string; accessibilityHint?: string; style?: StyleProp<ViewStyle>; color?: string;
}) {
  const palette = usePalette();
  const tint = color ?? palette.brand;
  const background = kind === 'primary' ? tint : kind === 'secondary' ? (color ? `${color}22` : palette.brandSoft)
    : kind === 'card' ? (palette.dark ? 'rgba(255,255,255,0.12)' : '#FFFFFF')
    : kind === 'destructive' ? palette.redSoft : 'transparent';
  const foreground = kind === 'primary' ? (palette.dark && !color ? '#06281A' : '#FFFFFF') : kind === 'destructive' ? palette.red : tint;
  return (
    <Pressable testID={testID} accessibilityRole="button" accessibilityLabel={title} accessibilityHint={accessibilityHint}
      accessibilityState={{ disabled: Boolean(disabled || busy), busy: Boolean(busy) }} disabled={disabled || busy}
      onPress={() => { Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {}); onPress(); }}
      style={({ pressed }) => [styles.button, { backgroundColor: background, opacity: disabled ? 0.45 : pressed ? 0.75 : 1 }, style]}>
      {busy ? <ActivityIndicator color={foreground} /> : symbol ? <SymbolView name={symbol} size={17} weight="semibold" tintColor={foreground} /> : null}
      <Text style={[styles.buttonText, { color: foreground }]} numberOfLines={3}>{title}</Text>
    </Pressable>
  );
}

// ---------------------------------------------------------------------------
// Callouts: a state explained in a sentence.
// ---------------------------------------------------------------------------

export function Callout({ tone, symbol, title, text, children, testID }: {
  tone: 'bad' | 'warn' | 'plain' | 'good'; symbol: SFSymbol; title: string; text?: string; children?: React.ReactNode; testID?: string;
}) {
  const palette = usePalette();
  const color = tone === 'bad' ? palette.red : tone === 'warn' ? palette.orange : tone === 'good' ? palette.green : palette.gray;
  const background = tone === 'bad' ? palette.redSoft : tone === 'warn' ? palette.orangeSoft : tone === 'good' ? palette.greenSoft : palette.graySoft;
  return (
    <View style={[styles.callout, { backgroundColor: background }]} testID={testID} accessibilityRole={tone === 'bad' ? 'alert' : 'summary'}>
      <View style={{ flexDirection: 'row', gap: 10 }}>
        <SymbolView name={symbol} size={19} tintColor={color} weight="semibold" style={{ marginTop: 1 }} />
        <View style={{ flex: 1 }}>
          <Text style={[type.headline, { fontSize: 16 }]}>{title}</Text>
          {text ? <Text style={[type.subhead, { color: system.label, opacity: 0.8, marginTop: 3, lineHeight: 20 }]}>{text}</Text> : null}
        </View>
      </View>
      {children ? <View style={{ marginTop: 12 }}>{children}</View> : null}
    </View>
  );
}

export function EmptyState({ symbol, title, text, children }: { symbol: SFSymbol; title: string; text?: string; children?: React.ReactNode }) {
  const palette = usePalette();
  return (
    <View style={styles.empty}>
      <View style={[styles.emptyIcon, { backgroundColor: palette.brandSoft }]}>
        <SymbolView name={symbol} size={30} tintColor={palette.brand} weight="medium" />
      </View>
      <Text style={[type.title3, { textAlign: 'center' }]}>{title}</Text>
      {text ? <Text style={[type.subhead, { textAlign: 'center', lineHeight: 21, marginTop: 6 }]}>{text}</Text> : null}
      {children ? <View style={{ marginTop: 20, alignSelf: 'stretch', gap: 10 }}>{children}</View> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  chip: { paddingHorizontal: 9, paddingVertical: 4, borderRadius: radius.pill, alignSelf: 'flex-start', alignItems: 'center' },
  chipSmall: { paddingHorizontal: 7, paddingVertical: 2.5 },
  chipText: { fontSize: 13, fontWeight: '600' },
  chipTextSmall: { fontSize: 12 },
  sectionHeader: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'flex-end', justifyContent: 'space-between', columnGap: 12, paddingHorizontal: 20, marginTop: 26, marginBottom: 8 },
  sectionTitle: { fontSize: 20, fontWeight: '700', letterSpacing: -0.45, color: system.label },
  sectionFooter: { fontSize: 13, color: system.secondaryLabel, paddingHorizontal: 20, marginTop: 8, lineHeight: 18 },
  card: { backgroundColor: system.card, borderRadius: radius.card, marginHorizontal: 16, overflow: 'hidden', borderCurve: 'continuous' },
  row: { flexDirection: 'row', alignItems: 'center', minHeight: 48, paddingHorizontal: 16, paddingVertical: 11, gap: 12 },
  rowLeading: { width: 28, alignItems: 'center', justifyContent: 'center' },
  rowMain: { flex: 1, minWidth: 0 },
  button: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8, minHeight: 50, borderRadius: 14, paddingHorizontal: 18, paddingVertical: 10, borderCurve: 'continuous' },
  buttonText: { fontSize: 17, fontWeight: '600', letterSpacing: -0.3, textAlign: 'center', flexShrink: 1 },
  callout: { borderRadius: 18, padding: 14, borderCurve: 'continuous' },
  empty: { alignItems: 'center', paddingHorizontal: 32, paddingVertical: 48 },
  emptyIcon: { width: 68, height: 68, borderRadius: 22, alignItems: 'center', justifyContent: 'center', marginBottom: 16 },
});

/** True from the first accessibility text size up, where side-by-side layouts stack instead of squeezing. */
export function useLargeText() {
  return useWindowDimensions().fontScale > 1.3;
}
