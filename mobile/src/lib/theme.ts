// Colors come from iOS's own semantic palette, so light mode, dark mode and Increase Contrast all follow the system.
// The brand and state colors are the few PoolPilot adds on top.

import { PlatformColor, useColorScheme } from 'react-native';

import type { AccountState } from './model';

export const system = {
  label: PlatformColor('label'),
  secondaryLabel: PlatformColor('secondaryLabel'),
  tertiaryLabel: PlatformColor('tertiaryLabel'),
  quaternaryLabel: PlatformColor('quaternaryLabel'),
  background: PlatformColor('systemGroupedBackground'),
  card: PlatformColor('secondarySystemGroupedBackground'),
  cardRaised: PlatformColor('tertiarySystemGroupedBackground'),
  fill: PlatformColor('tertiarySystemFill'),
  fillStrong: PlatformColor('secondarySystemFill'),
  separator: PlatformColor('separator'),
  link: PlatformColor('link'),
  green: PlatformColor('systemGreen'),
  red: PlatformColor('systemRed'),
  orange: PlatformColor('systemOrange'),
  yellow: PlatformColor('systemYellow'),
  blue: PlatformColor('systemBlue'),
  indigo: PlatformColor('systemIndigo'),
  purple: PlatformColor('systemPurple'),
  teal: PlatformColor('systemTeal'),
  gray: PlatformColor('systemGray'),
  gray3: PlatformColor('systemGray3'),
};

/** Hex values for places that need real color math (SVG gradients, tinted fills). */
export function usePalette() {
  const dark = useColorScheme() === 'dark';
  return {
    dark,
    brand: dark ? '#4FD69C' : '#1A7F52',
    brandDeep: dark ? '#173A2C' : '#214A3B',
    brandSoft: dark ? 'rgba(79,214,156,0.16)' : 'rgba(26,127,82,0.10)',
    track: dark ? 'rgba(255,255,255,0.10)' : 'rgba(60,60,67,0.10)',
    green: dark ? '#30D158' : '#34C759',
    red: dark ? '#FF453A' : '#FF3B30',
    orange: dark ? '#FF9F0A' : '#FF9500',
    yellow: dark ? '#FFD60A' : '#FFCC00',
    indigo: dark ? '#5E5CE6' : '#5856D6',
    blue: dark ? '#0A84FF' : '#007AFF',
    gray: dark ? '#8E8E93' : '#8E8E93',
    redSoft: dark ? 'rgba(255,69,58,0.16)' : 'rgba(255,59,48,0.09)',
    orangeSoft: dark ? 'rgba(255,159,10,0.16)' : 'rgba(255,149,0,0.10)',
    indigoSoft: dark ? 'rgba(94,92,230,0.20)' : 'rgba(88,86,214,0.10)',
    graySoft: dark ? 'rgba(142,142,147,0.20)' : 'rgba(142,142,147,0.14)',
    greenSoft: dark ? 'rgba(48,209,88,0.16)' : 'rgba(52,199,89,0.12)',
  };
}
export type Palette = ReturnType<typeof usePalette>;

export function stateColor(state: AccountState, palette: Palette) {
  return {
    ready: palette.green, reserve: palette.indigo, held: palette.gray, limit: palette.orange, signin: palette.red, down: palette.red, paused: palette.gray,
  }[state];
}

export function stateSoft(state: AccountState, palette: Palette) {
  return {
    ready: palette.greenSoft, reserve: palette.indigoSoft, held: palette.graySoft, limit: palette.orangeSoft, signin: palette.redSoft,
    down: palette.redSoft, paused: palette.graySoft,
  }[state];
}

/** Quota left: green when there's plenty, amber when it's getting low, red when it's nearly gone. */
export function levelColor(left: number, palette: Palette) {
  return left <= 10 ? palette.red : left < 25 ? palette.orange : palette.brand;
}

export const radius = { card: 22, row: 14, pill: 999 };
export const space = { gutter: 16, card: 16 };
