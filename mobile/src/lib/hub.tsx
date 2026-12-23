// One source of truth for the hub: its address, the last status it reported, and every action the app can take.
// Status is re-read every 15 seconds while the app is in front, and the last good copy is kept on the phone so the
// app opens instantly and still shows something when the hub is out of reach.

import AsyncStorage from '@react-native-async-storage/async-storage';
import * as Haptics from 'expo-haptics';
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { AppState } from 'react-native';

import { HubError, hubRequest } from './api';
import { plural } from './model';
import type { Account, AuthEvent, Snapshot, Stats } from './types';
import { useToast } from './toast';

const HUB_KEY = 'poolpilot.hub';
const CACHE_KEY = 'poolpilot.cache';
const POLL_MS = 15000;
const CACHE_WRITE_MIN_MS = 60000;

function hashString(value: string): string {
  let hash = 2166136261;
  for (let i = 0; i < value.length; i += 1) {
    hash ^= value.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${value.length}:${hash >>> 0}`;
}

export type Connection = 'idle' | 'ok' | 'unreachable' | 'forbidden' | 'unavailable' | 'error';

interface HubContextValue {
  ready: boolean;
  hub: string | null;
  snapshot: Snapshot | null;
  stats: Stats | null;
  updatedAt: number;
  connection: Connection;
  connectionMessage: string;
  loading: boolean;
  settling: boolean;
  showFable: boolean;
  /** False while the hub is unreachable or refusing this device: changes are disabled until it answers again. */
  writable: boolean;
  pending: Record<string, string>;
  connect: (hub: string) => Promise<Snapshot>;
  disconnect: () => Promise<void>;
  reload: () => Promise<void>;
  refreshNow: () => Promise<void>;
  settle: (target?: number) => Promise<boolean>;
  setPaused: (account: Account, paused: boolean) => Promise<void>;
  setReserve: (account: Account, reserve: boolean) => Promise<void>;
  spendReset: (account: Account, kind: 'standard' | 'fable') => Promise<boolean>;
  setModel: (provider: string, id: string, name: string, enabled: boolean) => Promise<void>;
  setShowFable: (show: boolean) => Promise<void>;
  setFallback: (enabled: boolean) => Promise<void>;
  history: (account?: string, before?: number) => Promise<AuthEvent[]>;
  request: <T>(path: string, body?: unknown, timeout?: number) => Promise<T>;
}

const HubContext = createContext<HubContextValue | null>(null);

export function useHub() {
  const value = useContext(HubContext);
  if (!value) throw new Error('useHub outside HubProvider');
  return value;
}

const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export function HubProvider({ children }: { children: React.ReactNode }) {
  const toast = useToast();
  const [ready, setReady] = useState(false);
  const [hub, setHub] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [updatedAt, setUpdatedAt] = useState(0);
  const [connection, setConnection] = useState<Connection>('idle');
  const [connectionMessage, setConnectionMessage] = useState('');
  const [loading, setLoading] = useState(false);
  const [settlingCount, setSettlingCount] = useState(0);
  const [pending, setPending] = useState<Record<string, string>>({});
  const [pendingFable, setPendingFable] = useState<boolean | null>(null);
  const hubRef = useRef<string | null>(null);
  const snapshotRef = useRef<Snapshot | null>(null);
  // A status read that left before a change was applied would show the change undone, so changes bump this and
  // older reads are dropped.
  const generation = useRef(0);
  const inFlight = useRef<Promise<void> | null>(null);
  const lastCachedHash = useRef('');
  const lastCachedAt = useRef(0);

  const request = useCallback(<T,>(path: string, body?: unknown, timeout?: number) => {
    if (!hubRef.current) return Promise.reject(new HubError('Connect to a hub first.', 'failed'));
    return hubRequest<T>(hubRef.current, path, body, timeout);
  }, []);

  const apply = useCallback((next: Snapshot, forcePersist = false) => {
    const now = Date.now();
    snapshotRef.current = next;
    setSnapshot(next);
    setUpdatedAt(now);
    setConnection('ok');
    setConnectionMessage('');
    const currentHub = hubRef.current;
    if (currentHub && (forcePersist || !lastCachedAt.current || now - lastCachedAt.current >= CACHE_WRITE_MIN_MS)) {
      const snapshotJson = JSON.stringify(next);
      const nextHash = hashString(`${currentHub}\0${snapshotJson}`);
      lastCachedAt.current = now;
      if (forcePersist || nextHash !== lastCachedHash.current) {
        lastCachedHash.current = nextHash;
        AsyncStorage.setItem(CACHE_KEY, `{"hub":${JSON.stringify(currentHub)},"snapshot":${snapshotJson},"at":${now}}`).catch(() => {});
      }
    }
  }, []);

  const reload = useCallback(async () => {
    if (!hubRef.current) return;
    if (inFlight.current) return inFlight.current;
    const started = generation.current;
    const run = (async () => {
      setLoading(true);
      try {
        const [next, nextStats] = await Promise.all([
          request<Snapshot>('/api/status'),
          request<Stats>('/api/stats').catch(() => null),
        ]);
        if (started !== generation.current) return;
        apply(next);
        if (nextStats) setStats(nextStats);
      } catch (error) {
        const failure = error as HubError;
        setConnection(failure.kind === 'unreachable' || failure.kind === 'timeout' ? 'unreachable'
          : failure.kind === 'forbidden' ? 'forbidden' : failure.kind === 'unavailable' ? 'unavailable' : 'error');
        setConnectionMessage(failure.message);
      } finally {
        setLoading(false);
        inFlight.current = null;
      }
    })();
    inFlight.current = run;
    return run;
  }, [apply, request]);

  // Boot: the saved hub and its last status, then a live read.
  useEffect(() => {
    (async () => {
      try {
        const saved = await AsyncStorage.getItem(HUB_KEY);
        if (saved) {
          hubRef.current = saved;
          setHub(saved);
          const cached = JSON.parse((await AsyncStorage.getItem(CACHE_KEY)) || 'null');
          if (cached?.hub === saved && cached.snapshot) {
            snapshotRef.current = cached.snapshot;
            lastCachedHash.current = hashString(`${saved}\0${JSON.stringify(cached.snapshot)}`);
            lastCachedAt.current = Number(cached.at) || Date.now();
            setSnapshot(cached.snapshot);
            setUpdatedAt(cached.at);
          }
        }
      } catch {}
      setReady(true);
      if (hubRef.current) reload();
    })();
  }, [reload]);

  // Poll while the app is in front; read at once when it comes back.
  useEffect(() => {
    if (!hub) return;
    let timer: ReturnType<typeof setInterval> | null = setInterval(() => reload(), POLL_MS);
    const subscription = AppState.addEventListener('change', (status) => {
      if (status === 'active') {
        reload();
        if (!timer) timer = setInterval(() => reload(), POLL_MS);
      } else if (timer) {
        clearInterval(timer);
        timer = null;
      }
    });
    return () => {
      if (timer) clearInterval(timer);
      subscription.remove();
    };
  }, [hub, reload]);

  const connect = useCallback(async (address: string) => {
    const next = await hubRequest<Snapshot>(address, '/api/status');
    if (!Array.isArray(next?.accounts) || typeof next.models !== 'object') {
      throw new HubError('That address answered, but not like a PoolPilot hub.', 'invalid');
    }
    hubRef.current = address;
    lastCachedHash.current = '';
    lastCachedAt.current = 0;
    setHub(address);
    await AsyncStorage.setItem(HUB_KEY, address);
    apply(next, true);
    hubRequest<Stats>(address, '/api/stats').then(setStats).catch(() => {});
    return next;
  }, [apply]);

  const disconnect = useCallback(async () => {
    hubRef.current = null;
    snapshotRef.current = null;
    lastCachedHash.current = '';
    lastCachedAt.current = 0;
    setHub(null);
    setSnapshot(null);
    setStats(null);
    setConnection('idle');
    await AsyncStorage.multiRemove([HUB_KEY, CACHE_KEY]).catch(() => {});
  }, []);

  /** Waits until the hub has read its accounts again after a change (its pass counter reaches `target`). */
  const settle = useCallback(async (target?: number) => {
    setSettlingCount((count) => count + 1);
    try {
      if (!Number.isFinite(target)) {
        await reload();
        return true;
      }
      for (const deadline = Date.now() + 45000; Date.now() < deadline;) {
        generation.current += 1;
        await reload();
        if ((snapshotRef.current?.passes_done ?? Infinity) >= (target as number)) return true;
        await pause(700);
      }
      toast.show('The hub is still updating. Its latest status will appear shortly.', 'info');
      return false;
    } finally {
      setSettlingCount((count) => count - 1);
    }
  }, [reload, toast]);

  const refreshNow = useCallback(async () => {
    try {
      const result = await request<{ settle?: number }>('/api/refresh', {});
      await settle(result.settle);
    } catch (error) {
      toast.show((error as Error).message, 'error');
      await reload();
    }
  }, [reload, request, settle, toast]);

  const patchAccount = useCallback((id: string, fields: Partial<Account>) => {
    const current = snapshotRef.current;
    if (!current) return;
    const next = { ...current, accounts: current.accounts.map((row) => (row.id === id ? { ...row, ...fields } : row)) };
    snapshotRef.current = next;
    setSnapshot(next);
  }, []);

  const mark = useCallback((key: string, value: string | null) => {
    setPending((current) => {
      const next = { ...current };
      if (value === null) delete next[key]; else next[key] = value;
      return next;
    });
  }, []);

  const setPaused = useCallback(async (account: Account, paused: boolean) => {
    const key = `pause:${account.id}`;
    mark(key, paused ? 'pausing' : 'resuming');
    generation.current += 1;
    patchAccount(account.id, { enabled: !paused, paused });
    Haptics.selectionAsync().catch(() => {});
    try {
      const result = await request<{ settle?: number }>(`/api/accounts/${account.id}/pause`, { paused });
      toast.show(paused ? `${account.label} paused. It takes no requests until you resume it.` : `${account.label} resumed.`, 'success');
      mark(key, null);
      settle(result.settle);
    } catch (error) {
      patchAccount(account.id, { enabled: account.enabled, paused: account.paused });
      mark(key, null);
      toast.show((error as Error).message, 'error');
      reload();
    }
  }, [mark, patchAccount, reload, request, settle, toast]);

  const setReserve = useCallback(async (account: Account, reserve: boolean) => {
    const key = `reserve:${account.id}`;
    mark(key, 'moving');
    generation.current += 1;
    patchAccount(account.id, { reserve });
    Haptics.selectionAsync().catch(() => {});
    try {
      const result = await request<{ settle?: number }>(`/api/accounts/${account.id}/reserve`, { reserve });
      toast.show(`${account.label} moved to ${reserve ? 'reserve' : 'the regular pool'}.`, 'success');
      mark(key, null);
      settle(result.settle);
    } catch (error) {
      patchAccount(account.id, { reserve: account.reserve });
      mark(key, null);
      toast.show((error as Error).message, 'error');
      reload();
    }
  }, [mark, patchAccount, reload, request, settle, toast]);

  const spendReset = useCallback(async (account: Account, kind: 'standard' | 'fable') => {
    const key = `reset:${account.id}`;
    mark(key, kind);
    try {
      const result = await request<{ message?: string; available?: number; settle?: number }>(
        `/api/accounts/${account.id}/reset`, kind === 'fable' ? { kind } : {}, 90000);
      const noun = kind === 'fable' ? 'Fable reset' : 'banked reset';
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
      toast.show(`${result.message ?? 'Reset used.'} ${result.available ? `${plural(result.available, noun)} left.` : `No ${noun}s left.`}`, 'success');
      await settle(result.settle);
      return true;
    } catch (error) {
      Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {});
      toast.show((error as Error).message, 'error');
      reload();
      return false;
    } finally {
      mark(key, null);
    }
  }, [mark, reload, request, settle, toast]);

  // Model switches run one at a time, each carrying the revision the previous one returned.
  const modelQueue = useRef<Promise<void>>(Promise.resolve());
  const setModel = useCallback((provider: string, id: string, name: string, enabled: boolean) => {
    const key = `model:${provider}/${id}`;
    mark(key, enabled ? 'on' : 'off');
    Haptics.selectionAsync().catch(() => {});
    const job = modelQueue.current.then(async () => {
      let failure: HubError | null = null;
      let done = false;
      for (let attempt = 0; attempt < 2 && !done; attempt++) {
        try {
          const result = await request<{ revision?: string }>('/api/models', {
            provider, id, enabled, revision: snapshotRef.current?.model_revision,
          });
          generation.current += 1;
          const current = snapshotRef.current;
          if (current) {
            const next = {
              ...current,
              model_revision: result.revision ?? current.model_revision,
              models: {
                ...current.models,
                [provider]: (current.models[provider] ?? []).map((model) => ((model.slug ?? model.id) === id ? { ...model, enabled } : model)),
              },
            };
            snapshotRef.current = next;
            setSnapshot(next);
          }
          done = true;
        } catch (error) {
          failure = error as HubError;
          if (failure.status !== 409 || attempt > 0) break;
          await reload();
        }
      }
      mark(key, null);
      if (done) {
        toast.show(`${name} is ${enabled ? 'on' : 'off'} for every device.`, 'success');
      } else {
        await reload();
        toast.show(failure?.status === 409 ? `${name} changed on another device. The current setting is shown.`
          : failure?.message ?? 'The model setting could not be saved.', 'error');
      }
    });
    modelQueue.current = job.catch(() => {});
    return job;
  }, [mark, reload, request, toast]);

  const setShowFable = useCallback(async (show: boolean) => {
    setPendingFable(show);
    generation.current += 1;
    try {
      await request('/api/display', { show_fable: show });
      const current = snapshotRef.current;
      if (current) {
        const next = { ...current, display: { ...current.display, show_fable: show } };
        snapshotRef.current = next;
        setSnapshot(next);
      }
    } catch (error) {
      toast.show((error as Error).message, 'error');
    } finally {
      setPendingFable(null);
    }
  }, [request, toast]);

  const setFallback = useCallback(async (enabled: boolean) => {
    mark('fallback', enabled ? 'on' : 'off');
    generation.current += 1;
    try {
      await request('/api/speed-policy', { ultrafast_fallback: enabled });
      const current = snapshotRef.current;
      if (current?.speed_policy) {
        const next = { ...current, speed_policy: { ...current.speed_policy, ultrafast_fallback: enabled } };
        snapshotRef.current = next;
        setSnapshot(next);
      }
      toast.show(enabled ? 'Ultrafast requests run as Fast when no Ultrafast account can take them.'
        : 'Ultrafast requests are rejected when no Ultrafast account can take them.', 'success');
    } catch (error) {
      toast.show((error as Error).message, 'error');
    } finally {
      mark('fallback', null);
    }
  }, [mark, request, toast]);

  const history = useCallback((account = '', before = 0) =>
    request<AuthEvent[]>(`/api/auth/history?account=${encodeURIComponent(account)}&before=${before}`), [request]);

  const showFable = pendingFable ?? snapshot?.display?.show_fable !== false;

  const value = useMemo<HubContextValue>(() => ({
    ready, hub, snapshot, stats, updatedAt, connection, connectionMessage, loading, settling: settlingCount > 0, showFable,
    writable: connection === 'ok' || connection === 'idle', pending, connect, disconnect, reload, refreshNow, settle, setPaused, setReserve, spendReset, setModel, setShowFable,
    setFallback, history, request,
  }), [ready, hub, snapshot, stats, updatedAt, connection, connectionMessage, loading, settlingCount, showFable, pending,
    connect, disconnect, reload, refreshNow, settle, setPaused, setReserve, spendReset, setModel, setShowFable, setFallback,
    history, request]);

  return <HubContext.Provider value={value}>{children}</HubContext.Provider>;
}
