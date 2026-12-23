// Provider sign-in for one account. The hub opens an OAuth session and hands back the provider's sign-in page; the
// page runs in a web view here, and when the provider sends the browser to its localhost callback, the app catches
// that address and relays it to the hub, which finishes the sign-in on its own proxy. When a provider won't sign in
// inside an app (some single sign-on pages refuse), Safari does the sign-in and the owner pastes the final address.

import * as Clipboard from 'expo-clipboard';
import * as Haptics from 'expo-haptics';
import { router, useLocalSearchParams } from 'expo-router';
import { SymbolView } from 'expo-symbols';
import * as WebBrowser from 'expo-web-browser';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ActivityIndicator, KeyboardAvoidingView, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import Animated, { FadeIn, ZoomIn } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';

import { Button, Callout, ProviderGlyph, Ring, type, useLargeText } from '@/components/ui';
import { useHub } from '@/lib/hub';
import { providerInfo } from '@/lib/model';
import { system, usePalette } from '@/lib/theme';
import type { SignInSession } from '@/lib/types';

const CALLBACKS: Record<string, { port: number; path: string }> = {
  codex: { port: 1455, path: '/auth/callback' }, claude: { port: 54545, path: '/callback' },
};

function isCallback(url: string, provider: string) {
  const callback = CALLBACKS[provider];
  if (!callback) return false;
  const match = /^http:\/\/(localhost|127\.0\.0\.1):(\d+)(\/[^?#]*)/i.exec(url);
  return Boolean(match && Number(match[2]) === callback.port && match[3] === callback.path);
}

const FAILURES: Record<string, string> = {
  wrong_account: 'The provider signed in a different account or workspace. Sign out of the provider first, then try again.',
  provider_declined: 'The provider sign-in was declined or cancelled.',
  not_saved: 'The proxy received the sign-in but couldn’t save the account. Try again.',
  proxy_rejected: 'The proxy rejected this sign-in. Try again.',
};

type Stage = 'preparing' | 'browser' | 'safari' | 'verifying' | 'complete' | 'error';

export default function SignInScreen() {
  const params = useLocalSearchParams<{ account?: string; provider?: string; label?: string }>();
  const hub = useHub();
  const palette = usePalette();
  const insets = useSafeAreaInsets();
  const target = params.account ? hub.snapshot?.accounts.find((row) => row.id === params.account) : null;
  const provider = target?.provider ?? params.provider ?? 'codex';
  const label = target?.label ?? params.label ?? '';
  const adding = !params.account;
  const company = providerInfo(provider).company;

  const [stage, setStage] = useState<Stage>('preparing');
  const [message, setMessage] = useState('');
  const [session, setSession] = useState<SignInSession | null>(null);
  const [deadline, setDeadline] = useState(0);
  const [duration, setDuration] = useState(300);
  const [now, setNow] = useState(Date.now());
  const [pasted, setPasted] = useState('');
  const [pasteError, setPasteError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [pageLoading, setPageLoading] = useState(true);
  const sessionRef = useRef<SignInSession | null>(null);
  const stageRef = useRef<Stage>('preparing');
  const relayed = useRef(false);
  const attempt = useRef(0);

  const go = (next: Stage, text = '') => {
    stageRef.current = next;
    setStage(next);
    setMessage(text);
  };

  const start = useCallback(async () => {
    const mine = ++attempt.current;
    relayed.current = false;
    sessionRef.current = null;
    setSession(null);
    setPasted('');
    setPasteError('');
    go('preparing');
    try {
      const created = params.account
        ? await hub.request<SignInSession>(`/api/accounts/${params.account}/reauth`, { source: 'web' })
        : await hub.request<SignInSession>('/api/accounts/add', { provider, label, source: 'web' });
      if (mine !== attempt.current) return;
      sessionRef.current = created;
      setSession(created);
      const seconds = created.expires_in ?? created.expires_at - Date.now() / 1000;
      setDuration(Math.max(1, seconds));
      setDeadline(Date.now() + seconds * 1000);
      setPageLoading(true);
      go('browser');
    } catch (error) {
      if (mine !== attempt.current) return;
      go('error', (error as Error).message);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params.account, provider, label]);

  useEffect(() => { start(); }, [start]);

  const pollingActive = Boolean(session) && !['complete', 'error'].includes(stage);

  // Ticks the countdown every second while the sign-in session is open.
  useEffect(() => {
    if (!pollingActive) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [pollingActive]);

  // Checks the session with the hub sequentially via chained setTimeout so slow responses never overlap.
  useEffect(() => {
    if (!pollingActive) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const poll = async () => {
      if (cancelled) return;
      const current = sessionRef.current;
      if (!current) return;
      try {
        const state = await hub.request<SignInSession>(`/api/reauth/${current.id}`);
        if (cancelled || sessionRef.current !== current) return;
        if (state.expires_in !== undefined) setDeadline(Date.now() + state.expires_in * 1000);
        if (state.status === 'wait') {
          if (state.callback_received && stageRef.current !== 'verifying') go('verifying');
          if (!cancelled) timer = setTimeout(poll, 1000);
          return;
        }
        sessionRef.current = null;
        if (state.status === 'ok') {
          Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
          go('complete', state.duplicate
            ? `This account is already in the pool as ${state.label}. Its sign-in was refreshed; no new account was added.`
            : (() => {
              const name = state.label || label;
              const row = hub.snapshot?.accounts.find((account) => account.id === (state.account_id ?? params.account));
              if (row && !row.enabled) return `${name} is signed in again. It’s still paused: resume it to put it back in the pool.`;
              return adding ? `${name} is ready on all your connected devices.` : `${name} is signed in again and back in the pool.`;
            })());
          hub.refreshNow();
        } else {
          Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
          go('error', state.status === 'expired' ? 'This sign-in window expired. Try again for a fresh one.'
            : state.status === 'cancelled' ? 'Sign-in was cancelled.'
              : FAILURES[state.reason ?? ''] ?? 'The hub couldn’t confirm this sign-in. Try again.');
          hub.reload();
        }
      } catch (error) {
        if (cancelled || sessionRef.current !== current) return;
        const status = (error as { status?: number }).status;
        if (status && [403, 404, 410].includes(status)) {
          sessionRef.current = null;
          go('error', 'This sign-in session is no longer available. Try again for a fresh one.');
          return;
        }
        if (!cancelled) timer = setTimeout(poll, 1000);
      }
    };
    timer = setTimeout(poll, 1000);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [pollingActive, session, hub, label, adding, params.account]);

  const relay = useCallback(async (url: string) => {
    const current = sessionRef.current;
    if (!current || relayed.current) return false;
    relayed.current = true;
    setSubmitting(true);
    try {
      const state = await hub.request<SignInSession>(`/api/reauth/${current.id}/callback`, { redirect_url: url });
      if (/[?&]error=/.test(url)) {
        go('verifying', 'The provider reported the sign-in was declined. Checking with the hub…');
      } else {
        go('verifying');
      }
      if (state.status !== 'wait') setNow(Date.now());
      return true;
    } catch (error) {
      relayed.current = false;
      setPasteError((error as Error).message);
      if (stageRef.current === 'browser') go('error', (error as Error).message);
      return false;
    } finally {
      setSubmitting(false);
    }
  }, [hub]);

  const close = async () => {
    const current = sessionRef.current;
    attempt.current += 1;
    if (current && ['preparing', 'browser', 'safari'].includes(stageRef.current) && !relayed.current) {
      hub.request(`/api/reauth/${current.id}/cancel`, {}).catch(() => {});
    }
    router.back();
  };

  const openSafari = async () => {
    if (!session?.url) return;
    go('safari');
    await WebBrowser.openBrowserAsync(session.url, { presentationStyle: WebBrowser.WebBrowserPresentationStyle.PAGE_SHEET }).catch(() => {});
  };

  const submitPaste = async () => {
    const value = pasted.trim();
    if (!isCallback(value, provider)) {
      setPasteError(`Paste the full address that starts with http://localhost:${CALLBACKS[provider]?.port ?? ''}.`);
      return;
    }
    setPasteError('');
    await relay(value);
  };

  const remaining = Math.max(0, Math.ceil((deadline - now) / 1000));
  const left = duration ? Math.min(100, (remaining / duration) * 100) : 0;
  const large = useLargeText();
  const title = adding ? `Add ${label}` : `Sign in to ${label}`;

  return (
    <KeyboardAvoidingView behavior="padding" style={{ flex: 1, backgroundColor: system.background }}>
      <View style={[styles.bar, { paddingTop: 14 }]}>
        <Pressable onPress={close} hitSlop={10} accessibilityRole="button" testID="signin-close" disabled={stage === 'complete'}
          style={{ opacity: stage === 'complete' ? 0 : 1 }}
          accessibilityLabel={stage === 'complete' ? 'Done' : stage === 'verifying' || stage === 'error' ? 'Close' : 'Cancel sign-in'}>
          <Text style={[styles.barButton, { color: palette.brand }, stage === 'complete' && { fontWeight: '600' }]} maxFontSizeMultiplier={1.4} numberOfLines={1}>
            {stage === 'complete' ? 'Done' : stage === 'verifying' || stage === 'error' ? 'Close' : 'Cancel'}
          </Text>
        </Pressable>
        <View style={styles.barTitle}>
          <ProviderGlyph provider={provider} size={22} />
          {large ? null : <Text style={[type.headline, { flexShrink: 1 }]} numberOfLines={1} ellipsizeMode="middle">{title}</Text>}
        </View>
        <View style={{ width: 56, alignItems: 'flex-end' }}>
          {['browser', 'safari'].includes(stage) && deadline ? (
            <Ring left={left} size={28} stroke={3} color={remaining < 60 ? palette.orange : palette.brand}>
              <Text style={styles.ringText} maxFontSizeMultiplier={1} accessibilityLabel={`${Math.floor(remaining / 60)} minutes ${remaining % 60} seconds left to sign in`}>
                {remaining >= 60 ? `${Math.ceil(remaining / 60)}m` : `${remaining}s`}
              </Text>
            </Ring>
          ) : null}
        </View>
      </View>

      {large ? <Text style={[type.headline, { paddingHorizontal: 16, paddingBottom: 8 }]} accessibilityRole="header">{title}</Text> : null}
      {stage === 'browser' && session?.url ? (
        <View style={{ flex: 1 }}>
          <View style={styles.webWrap}>
            <WebView source={{ uri: session.url }} style={{ flex: 1 }} incognito sharedCookiesEnabled={false} testID="signin-webview"
              onLoadEnd={() => setTimeout(() => setPageLoading(false), 350)}
              onShouldStartLoadWithRequest={(request) => {
                if (isCallback(request.url, provider)) {
                  relay(request.url);
                  return false;
                }
                return true;
              }}
              onError={(event) => {
                if (!isCallback(event.nativeEvent.url ?? '', provider) && !relayed.current) {
                  setPageLoading(false);
                }
              }} />
            {pageLoading ? <View style={styles.webLoading}><ActivityIndicator /></View> : null}
          </View>
          <View style={[styles.footer, { paddingBottom: insets.bottom + 10 }]}>
            {large ? <View style={{ flex: 1 }} /> : (
              <Text style={[type.footnote, { flex: 1, lineHeight: 17 }]}>
                Sign in with {company}. Google or Apple sign-in not working here?
              </Text>
            )}
            <Pressable onPress={openSafari} hitSlop={8} accessibilityRole="button" testID="use-safari">
              <Text style={{ color: palette.brand, fontWeight: '600', fontSize: 15 }} maxFontSizeMultiplier={1.6}>{large ? 'Not working? Use Safari' : 'Use Safari'}</Text>
            </Pressable>
          </View>
        </View>
      ) : (
        <ScrollView contentContainerStyle={[styles.center, { paddingBottom: insets.bottom + 24 }]} keyboardShouldPersistTaps="handled">
          {stage === 'preparing' ? (
            <Animated.View entering={FadeIn} style={styles.state}>
              <ActivityIndicator size="large" />
              <Text style={[type.headline, { marginTop: 16 }]}>Preparing a secure sign-in…</Text>
            </Animated.View>
          ) : stage === 'safari' ? (
            <Animated.View entering={FadeIn} style={{ gap: 14 }}>
              <Text style={type.title3}>Finish in Safari</Text>
              <Step n={1} text={`Sign in with ${company} in Safari.`} />
              <Step n={2} text={`Safari ends on a page that can’t load, at an address starting with http://localhost:${CALLBACKS[provider]?.port}. That’s expected.`} />
              <Step n={3} text="Copy that whole address, come back, and paste it here." />
              <View style={styles.pasteRow}>
                <TextInput value={pasted} onChangeText={(text) => { setPasted(text); setPasteError(''); }} placeholder={`http://localhost:${CALLBACKS[provider]?.port}/…`}
                  placeholderTextColor={system.tertiaryLabel as unknown as string} autoCapitalize="none" autoCorrect={false} keyboardType="url"
                  style={styles.pasteInput} accessibilityLabel="Final sign-in address" testID="callback-input" multiline />
                <Pressable onPress={async () => { const text = await Clipboard.getStringAsync().catch(() => ''); if (text) { setPasted(text.trim()); setPasteError(''); } }}
                  hitSlop={8} accessibilityRole="button" accessibilityLabel="Paste" testID="paste-callback">
                  <SymbolView name="doc.on.clipboard" size={20} tintColor={palette.brand} />
                </Pressable>
              </View>
              {pasteError ? <Text style={[type.footnote, { color: palette.red }]}>{pasteError}</Text> : null}
              <Button title="Complete Sign-In" busy={submitting} disabled={!pasted.trim()} onPress={submitPaste} testID="submit-callback" />
              <Button title="Open Safari Again" kind="secondary" symbol="safari" onPress={openSafari} />
              <Button title="Sign In Here Instead" kind="plain" onPress={() => { setPageLoading(true); go('browser'); }} />
            </Animated.View>
          ) : stage === 'verifying' ? (
            <Animated.View entering={FadeIn} style={styles.state}>
              <ActivityIndicator size="large" />
              <Text style={[type.headline, { marginTop: 16, textAlign: 'center' }]}>Sign-in received</Text>
              <Text style={[type.subhead, { marginTop: 6, textAlign: 'center', lineHeight: 20 }]}>
                {message || 'Verifying the saved account on the hub…'} You can close this; the hub finishes on its own.
              </Text>
            </Animated.View>
          ) : stage === 'complete' ? (
            <Animated.View entering={ZoomIn.springify().damping(14)} style={styles.state}>
              <View style={[styles.badge, { backgroundColor: palette.greenSoft }]}>
                <SymbolView name="checkmark" size={38} weight="bold" tintColor={palette.green} />
              </View>
              <Text style={[type.title2, { marginTop: 18, textAlign: 'center' }]}>{adding ? 'Account added' : 'Signed in'}</Text>
              <Text style={[type.subhead, { marginTop: 8, textAlign: 'center', lineHeight: 21 }]}>{message}</Text>
              <Button title="Done" onPress={() => router.back()} style={{ marginTop: 28, alignSelf: 'stretch' }} testID="signin-done" />
            </Animated.View>
          ) : (
            <Animated.View entering={FadeIn} style={{ gap: 14 }}>
              <Callout tone="bad" symbol="exclamationmark.triangle.fill" title="Sign-in didn’t finish" text={message} testID="signin-error" />
              <Button title="Try Again" symbol="arrow.clockwise" onPress={start} testID="signin-retry" />
              <Button title="Close" kind="plain" onPress={() => router.back()} />
            </Animated.View>
          )}
        </ScrollView>
      )}
    </KeyboardAvoidingView>
  );
}

function Step({ n, text }: { n: number; text: string }) {
  const palette = usePalette();
  return (
    <View style={{ flexDirection: 'row', gap: 12 }}>
      <View style={[styles.stepNum, { backgroundColor: palette.brandSoft }]}><Text style={{ color: palette.brand, fontWeight: '700', fontSize: 13 }}>{n}</Text></View>
      <Text style={[type.callout, { flex: 1, lineHeight: 21 }]}>{text}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  bar: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, paddingBottom: 12, gap: 8 },
  barButton: { fontSize: 17, minWidth: 56 },
  barTitle: { flex: 1, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8 },
  ringText: { fontSize: 9, fontWeight: '700', color: system.secondaryLabel },
  webWrap: { flex: 1, borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: system.separator as unknown as string, backgroundColor: '#fff' },
  webLoading: { position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, alignItems: 'center', justifyContent: 'center', backgroundColor: system.background },
  footer: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, paddingTop: 10, backgroundColor: system.card },
  center: { flexGrow: 1, justifyContent: 'center', padding: 24 },
  state: { alignItems: 'center', paddingHorizontal: 12 },
  badge: { width: 84, height: 84, borderRadius: 42, alignItems: 'center', justifyContent: 'center' },
  pasteRow: { flexDirection: 'row', alignItems: 'center', gap: 10, backgroundColor: system.card, borderRadius: 14, paddingHorizontal: 14, borderCurve: 'continuous' },
  pasteInput: { flex: 1, fontSize: 15, fontFamily: 'Menlo', color: system.label, paddingVertical: 14, minHeight: 50 },
  stepNum: { width: 24, height: 24, borderRadius: 12, alignItems: 'center', justifyContent: 'center' },
});
