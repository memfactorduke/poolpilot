// Short confirmations and failures, shown as a banner that drops in under the status bar. One at a time: a new one
// replaces the old, errors stay a little longer, and a tap dismisses.

import { SymbolView } from 'expo-symbols';
import React, { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';
import Animated, { FadeInUp, FadeOutUp, LinearTransition } from 'react-native-reanimated';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { system, usePalette } from './theme';

type Tone = 'success' | 'error' | 'info';
interface Toast { id: number; message: string; tone: Tone }
interface ToastContextValue { show: (message: string, tone?: Tone) => void }

const ToastContext = createContext<ToastContextValue | null>(null);

export function useToast() {
  const value = useContext(ToastContext);
  if (!value) throw new Error('useToast outside ToastProvider');
  return value;
}

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toast, setToast] = useState<Toast | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const counter = useRef(0);
  const insets = useSafeAreaInsets();
  const palette = usePalette();

  const dismiss = useCallback(() => {
    if (timer.current) clearTimeout(timer.current);
    setToast(null);
  }, []);

  const show = useCallback((message: string, tone: Tone = 'info') => {
    if (!message) return;
    if (timer.current) clearTimeout(timer.current);
    counter.current += 1;
    setToast({ id: counter.current, message, tone });
    timer.current = setTimeout(() => setToast(null), tone === 'error' ? 6500 : 3800);
  }, []);

  const value = useMemo(() => ({ show }), [show]);
  const tint = toast?.tone === 'error' ? palette.red : toast?.tone === 'success' ? palette.green : palette.blue;
  const symbol = toast?.tone === 'error' ? 'exclamationmark.triangle.fill' : toast?.tone === 'success' ? 'checkmark.circle.fill' : 'info.circle.fill';

  return (
    <ToastContext.Provider value={value}>
      {children}
      <View pointerEvents="box-none" style={[StyleSheet.absoluteFill, { paddingTop: insets.top + 6 }]}>
        {toast ? (
          <Animated.View key={toast.id} entering={FadeInUp.springify().damping(18)} exiting={FadeOutUp.duration(180)}
            layout={LinearTransition} style={styles.wrap}>
            <Pressable onPress={dismiss} accessibilityRole="alert" accessibilityHint="Dismisses this message" testID="toast"
              style={[styles.toast, { backgroundColor: palette.dark ? '#2C2C2E' : '#FFFFFF' }]}>
              <SymbolView name={symbol} tintColor={tint} size={20} />
              <Text style={styles.text}>{toast.message}</Text>
            </Pressable>
          </Animated.View>
        ) : null}
      </View>
    </ToastContext.Provider>
  );
}

const styles = StyleSheet.create({
  wrap: { paddingHorizontal: 14 },
  toast: {
    flexDirection: 'row', alignItems: 'center', gap: 10, paddingVertical: 12, paddingHorizontal: 14, borderRadius: 18,
    shadowColor: '#000', shadowOpacity: 0.16, shadowRadius: 18, shadowOffset: { width: 0, height: 6 },
  },
  text: { flex: 1, fontSize: 15, lineHeight: 20, color: system.label, fontWeight: '500' },
});
