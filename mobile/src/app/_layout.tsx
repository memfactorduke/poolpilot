import { DarkTheme, DefaultTheme, Stack, ThemeProvider } from 'expo-router';
import * as SplashScreen from 'expo-splash-screen';
import { useEffect } from 'react';
import { useColorScheme } from 'react-native';

import { HubProvider, useHub } from '@/lib/hub';
import { ToastProvider } from '@/lib/toast';

SplashScreen.preventAutoHideAsync().catch(() => {});

function Root() {
  const { ready, hub } = useHub();
  useEffect(() => {
    if (ready) SplashScreen.hideAsync().catch(() => {});
  }, [ready]);
  if (!ready) return null;
  return (
    <Stack screenOptions={{ headerBackButtonDisplayMode: 'minimal' }}>
      <Stack.Screen name="index" options={{ headerShown: false, animation: 'none' }} />
      <Stack.Screen name="+not-found" options={{ headerShown: false, animation: 'none' }} />
      <Stack.Protected guard={Boolean(hub)}>
        <Stack.Screen name="(tabs)" options={{ headerShown: false }} />
        <Stack.Screen name="add-account" options={{ presentation: 'formSheet', headerShown: false, sheetAllowedDetents: [0.62, 1], sheetGrabberVisible: true, sheetCornerRadius: 28 }} />
        <Stack.Screen name="sign-in" options={{ presentation: 'modal', headerShown: false, gestureEnabled: false }} />
      </Stack.Protected>
      <Stack.Protected guard={!hub}>
        <Stack.Screen name="connect" options={{ headerShown: false, animation: 'fade' }} />
      </Stack.Protected>
    </Stack>
  );
}

export default function RootLayout() {
  const scheme = useColorScheme();
  return (
    <ThemeProvider value={scheme === 'dark' ? DarkTheme : DefaultTheme}>
      <ToastProvider>
        <HubProvider>
          <Root />
        </HubProvider>
      </ToastProvider>
    </ThemeProvider>
  );
}
