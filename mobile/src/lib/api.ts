// Talks to the hub's dashboard API. The hub admits a request when Tailscale Serve vouches for an allowed user, so the
// phone needs Tailscale connected and nothing else; writes must also carry the hub's public URL as their Origin.

export class HubError extends Error {
  status?: number;
  kind: 'unreachable' | 'timeout' | 'forbidden' | 'unavailable' | 'failed' | 'invalid';
  constructor(message: string, kind: HubError['kind'], status?: number) {
    super(message);
    this.kind = kind;
    this.status = status;
  }
}

/** Accepts "hub.tailnet.ts.net:8319", "https://hub…:8319/", or a pasted dashboard link, and returns the origin. */
export function normalizeHubUrl(input: string): string | null {
  let text = input.trim();
  if (!text) return null;
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = `https://${text}`;
  const match = /^(https?):\/\/([^/?#\s:@]+)(?::(\d{1,5}))?(?:[/?#].*)?$/i.exec(text);
  if (!match) return null;
  const [, scheme, host, port] = match;
  if (!host.includes('.') && host !== 'localhost') return null;
  const lowerScheme = scheme.toLowerCase();
  const keepPort = port && !((lowerScheme === 'https' && port === '443') || (lowerScheme === 'http' && port === '80'));
  return `${lowerScheme}://${host.toLowerCase()}${keepPort ? `:${port}` : ''}`;
}

export async function hubRequest<T>(hub: string, path: string, body?: unknown, timeout = 15000): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const options: RequestInit = body === undefined
    ? { headers: { Accept: 'application/json' } }
    : {
      method: 'POST',
      // The hub refuses a change unless Origin is exactly its public URL, as a browser on the dashboard would send.
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', Origin: hub },
      body: JSON.stringify(body),
    };
  let response: Response;
  let text: string;
  try {
    response = await fetch(hub + path, { ...options, signal: controller.signal, cache: 'no-store' });
    text = await response.text();
  } catch (error) {
    if ((error as Error)?.name === 'AbortError') {
      throw new HubError(body === undefined ? 'The hub took too long to respond.'
        : 'The action timed out. It may still finish on the hub; check before trying again.', 'timeout');
    }
    throw new HubError('Can’t reach the hub. Check that Tailscale is connected on this iPhone.', 'unreachable');
  } finally {
    clearTimeout(timer);
  }
  let payload: unknown = null;
  try { payload = JSON.parse(text); } catch { payload = null; }
  if (!response.ok) {
    const message = typeof (payload as { error?: unknown })?.error === 'string' && (payload as { error: string }).error.trim()
      ? (payload as { error: string }).error : null;
    if (response.status === 401 || response.status === 403) {
      throw new HubError(message ?? 'This device isn’t allowed to manage the hub.', 'forbidden', response.status);
    }
    if ([502, 503, 504].includes(response.status)) {
      throw new HubError(message ?? `The hub is temporarily unavailable (${response.status}).`, 'unavailable', response.status);
    }
    throw new HubError(message ?? `Request failed (${response.status}).`, 'failed', response.status);
  }
  if (payload === null || typeof payload !== 'object') {
    throw new HubError(text.trim() ? 'That address answered, but not like a PoolPilot hub.' : 'The hub returned an empty response.', 'invalid');
  }
  return payload as T;
}
