import * as Clipboard from 'expo-clipboard';
import * as Haptics from 'expo-haptics';
import { SymbolView } from 'expo-symbols';
import { useState } from 'react';
import { KeyboardAvoidingView, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import Animated, { FadeInDown } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import Svg, { Path, Rect } from 'react-native-svg';

import { Button, Callout, type } from '@/components/ui';
import { HubError, normalizeHubUrl } from '@/lib/api';
import { useHub } from '@/lib/hub';
import { system, usePalette } from '@/lib/theme';

function Mark({ size = 84 }: { size?: number }) {
  return (
    <Svg width={size} height={size} viewBox="0 0 64 64">
      <Rect width={64} height={64} rx={15} fill="#214a3b" />
      <Path d="M15 22c4 0 5.5-4 9-4s5 4 8 4 4.5-4 8-4 5 4 9 4m-34 10c4 0 5.5-4 9-4s5 4 8 4 4.5-4 8-4 5 4 9 4m-34 10c4 0 5.5-4 9-4s5 4 8 4 4.5-4 8-4 5 4 9 4"
        stroke="#b9f0c9" strokeWidth={3.5} strokeLinecap="round" fill="none" />
    </Svg>
  );
}

export default function ConnectScreen() {
  const { connect } = useHub();
  const palette = usePalette();
  const insets = useSafeAreaInsets();
  const [address, setAddress] = useState('');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<{ title: string; text: string } | null>(null);

  const submit = async () => {
    const hub = normalizeHubUrl(address);
    if (!hub) {
      setProblem({ title: 'That doesn’t look like a hub address.', text: 'Use the dashboard’s address, like https://hub.your-tailnet.ts.net:8319.' });
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
      return;
    }
    setBusy(true);
    setProblem(null);
    try {
      await connect(hub);
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
    } catch (error) {
      const failure = error as HubError;
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
      setProblem(failure.kind === 'unreachable' || failure.kind === 'timeout'
        ? { title: 'Can’t reach that address.', text: 'Check that Tailscale is on for this iPhone and the address includes the dashboard’s port (usually 8319).' }
        : failure.kind === 'forbidden'
          ? { title: 'The hub turned this iPhone away.', text: 'Sign in to Tailscale on this iPhone with an account the hub allows (its list of allowed Tailscale users).' }
          : { title: 'Couldn’t connect.', text: failure.message });
    } finally {
      setBusy(false);
    }
  };

  const paste = async () => {
    const text = await Clipboard.getStringAsync().catch(() => '');
    if (text) setAddress(text.trim());
  };

  return (
    <KeyboardAvoidingView behavior="padding" style={{ flex: 1, backgroundColor: system.background }}>
      <ScrollView contentContainerStyle={[styles.page, { paddingTop: insets.top + 56, paddingBottom: insets.bottom + 24 }]} keyboardShouldPersistTaps="handled">
        <Animated.View entering={FadeInDown.duration(420)} style={{ alignItems: 'center' }}>
          <Mark />
          <Text style={[type.largeTitle, { marginTop: 20, textAlign: 'center' }]}>PoolPilot</Text>
          <Text style={[type.callout, { color: system.secondaryLabel, textAlign: 'center', marginTop: 8, lineHeight: 22 }]}>
            See and manage your shared Codex and Claude accounts from anywhere on your tailnet.
          </Text>
        </Animated.View>

        <Animated.View entering={FadeInDown.delay(90).duration(420)} style={{ marginTop: 36, gap: 10 }}>
          <Text style={[type.footnote, { marginLeft: 4 }]}>HUB ADDRESS</Text>
          <View style={styles.field}>
            <SymbolView name="link" size={18} tintColor={system.tertiaryLabel as unknown as string} />
            <TextInput value={address} onChangeText={(text) => { setAddress(text); setProblem(null); }} placeholder="https://hub.tailnet.ts.net:8319"
              placeholderTextColor={system.tertiaryLabel as unknown as string} autoCapitalize="none" autoCorrect={false} keyboardType="url"
              textContentType="URL" returnKeyType="go" onSubmitEditing={submit} style={styles.input} editable={!busy}
              accessibilityLabel="Hub address" testID="hub-address" clearButtonMode="while-editing" />
            {!address ? (
              <Pressable onPress={paste} hitSlop={8} accessibilityRole="button" accessibilityLabel="Paste address" testID="paste-address">
                <Text style={{ color: palette.brand, fontSize: 16, fontWeight: '600' }}>Paste</Text>
              </Pressable>
            ) : null}
          </View>
          {problem ? <Callout tone="bad" symbol="exclamationmark.triangle.fill" title={problem.title} text={problem.text} testID="connect-problem" /> : null}
          <Button title={busy ? 'Connecting…' : 'Connect'} busy={busy} disabled={!address.trim()} onPress={submit} testID="connect" style={{ marginTop: 6 }} />
        </Animated.View>

        <Animated.View entering={FadeInDown.delay(180).duration(420)} style={styles.steps}>
          <Step symbol="network" text="Turn on Tailscale on this iPhone, signed in as an account the hub allows." />
          <Step symbol="safari" text="Use the same address you open the web dashboard at." />
          <Step symbol="lock.shield" text="Nothing secret is stored here. The hub keeps every credential." />
        </Animated.View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

function Step({ symbol, text }: { symbol: 'network' | 'safari' | 'lock.shield'; text: string }) {
  const palette = usePalette();
  return (
    <View style={{ flexDirection: 'row', gap: 12, alignItems: 'flex-start' }}>
      <SymbolView name={symbol} size={20} tintColor={palette.brand} style={{ marginTop: 1 }} />
      <Text style={[type.subhead, { flex: 1, lineHeight: 20 }]}>{text}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  page: { paddingHorizontal: 24, flexGrow: 1 },
  field: {
    flexDirection: 'row', alignItems: 'center', gap: 10, backgroundColor: system.card, borderRadius: 14, paddingHorizontal: 14, minHeight: 52,
    borderCurve: 'continuous',
  },
  input: { flex: 1, fontSize: 17, color: system.label, paddingVertical: 14 },
  steps: { marginTop: 36, gap: 16, paddingHorizontal: 4 },
});
