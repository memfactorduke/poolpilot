import { router } from 'expo-router';
import { useState } from 'react';
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { SymbolView } from 'expo-symbols';

import { Button, ProviderGlyph, type } from '@/components/ui';
import { useHub } from '@/lib/hub';
import { system, usePalette } from '@/lib/theme';

const CHOICES = [
  { provider: 'codex', name: 'Codex', detail: 'A ChatGPT plan, signed in with OpenAI' },
  { provider: 'claude', name: 'Claude', detail: 'A Claude plan, signed in with Anthropic' },
] as const;

export default function AddAccountSheet() {
  const { snapshot, writable } = useHub();
  const palette = usePalette();
  const [provider, setProvider] = useState<'codex' | 'claude'>('codex');
  const [label, setLabel] = useState('');
  const name = label.trim();
  const taken = Boolean(name) && (snapshot?.accounts ?? []).some((row) => row.provider === provider && row.label.toLowerCase() === name.toLowerCase());

  const go = () => {
    if (!name || !writable) return;
    router.replace({ pathname: '/sign-in', params: { provider, label: name } });
  };

  return (
    // A full-height sheet that scrolls, so the form stays reachable at every text size and above the keyboard.
    <ScrollView style={{ flex: 1, backgroundColor: system.background }} contentContainerStyle={styles.page}
      keyboardShouldPersistTaps="handled" automaticallyAdjustKeyboardInsets keyboardDismissMode="interactive">
        <View style={styles.head}>
          <Text style={[type.title2, { flex: 1 }]} accessibilityRole="header">Add an account</Text>
          <Pressable onPress={() => router.back()} hitSlop={10} accessibilityRole="button" accessibilityLabel="Close" testID="close-add">
            <View style={[styles.close, { backgroundColor: system.fill }]}>
              <SymbolView name="xmark" size={13} weight="bold" tintColor={system.secondaryLabel as unknown as string} />
            </View>
          </Pressable>
        </View>
        <Text style={[type.subhead, { lineHeight: 20, marginTop: 6 }]}>
          Sign in once and the hub stores the account and shares it with every device.
        </Text>

        <View style={{ gap: 10, marginTop: 22 }} accessibilityRole="radiogroup">
          {CHOICES.map((choice) => {
            const selected = provider === choice.provider;
            return (
              <Pressable key={choice.provider} onPress={() => setProvider(choice.provider)} testID={`choose-${choice.provider}`}
                accessibilityRole="radio" accessibilityState={{ selected }} accessibilityLabel={`${choice.name}, ${choice.detail}`}
                style={[styles.choice, { borderColor: selected ? palette.brand : 'transparent' }]}>
                <ProviderGlyph provider={choice.provider} size={38} />
                <View style={{ flex: 1 }}>
                  <Text style={type.headline}>{choice.name}</Text>
                  <Text style={type.footnote}>{choice.detail}</Text>
                </View>
                <SymbolView name={selected ? 'checkmark.circle.fill' : 'circle'} size={24}
                  tintColor={selected ? palette.brand : (system.tertiaryLabel as unknown as string)} />
              </Pressable>
            );
          })}
        </View>

        <Text style={[type.footnote, { marginTop: 22, marginLeft: 4 }]}>NAME</Text>
        <TextInput value={label} onChangeText={setLabel} placeholder={provider === 'codex' ? 'e.g. Work Pro' : 'e.g. Design Max'}
          placeholderTextColor={system.tertiaryLabel as unknown as string} style={styles.input} maxLength={60} autoCorrect={false}
          returnKeyType="next" onSubmitEditing={go} accessibilityLabel="Account name" testID="account-name" />
        <Text style={[type.footnote, { marginTop: 8, marginLeft: 4, lineHeight: 18 }, taken && { color: palette.orange }]}>
          {taken ? `A ${provider === 'codex' ? 'Codex' : 'Claude'} account is already called “${name}”. Signing in to the same account only refreshes it.`
            : 'Only you see this name, in the app, the dashboard and the menu.'}
        </Text>
        {!writable ? (
          <Text style={[type.footnote, { marginTop: 18, color: palette.red }]}>The hub isn’t answering this iPhone, so accounts can’t be added right now.</Text>
        ) : null}
        <Button title="Continue to Sign-In" symbol="arrow.right" disabled={!name || !writable} onPress={go} style={{ marginTop: 24 }} testID="continue-add" />
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  page: { padding: 22, paddingTop: 26, paddingBottom: 34 },
  head: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  close: { width: 30, height: 30, borderRadius: 15, alignItems: 'center', justifyContent: 'center' },
  choice: {
    flexDirection: 'row', alignItems: 'center', gap: 12, padding: 14, borderRadius: 18, backgroundColor: system.card, borderWidth: 2,
    borderCurve: 'continuous',
  },
  input: { marginTop: 8, backgroundColor: system.card, borderRadius: 14, paddingHorizontal: 16, paddingVertical: 15, fontSize: 17, color: system.label, borderCurve: 'continuous' },
});
