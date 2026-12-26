// Shapes of the hub's dashboard API, as dashboard.py serves them. Fields the app doesn't read are left out.

export type Provider = 'codex' | 'claude' | 'xai' | (string & {});

export interface QuotaWindow {
  used: number | null;
  reset: string | number | null;
}

export interface ResetBank {
  available: number;
  next_expiry: string | null;
  clears_session?: boolean;
}

export interface UltrafastCheck {
  verdict?: string;
  tok_s?: number;
  checked_at?: number;
  model?: string;
}

export interface Account {
  id: string;
  label: string;
  plan: string;
  weight: number | null;
  capacity_known: boolean;
  provider: Provider;
  enabled: boolean;
  paused: boolean;
  available: boolean;
  reserve: boolean;
  priority?: number;
  status: string;
  cooldown_until?: string | number | null;
  ultrafast: boolean;
  ultrafast_models?: string[];
  ultrafast_source?: string | null;
  ultrafast_check?: UltrafastCheck | null;
  models?: string[];
  quota?: Record<string, QuotaWindow | null>;
  resets?: ResetBank | null;
  fable_resets?: ResetBank | null;
  requires_sign_in: boolean;
  access_token_expires_at?: string | number | null;
  last_refresh?: string | number | null;
  sign_in_required_at?: string | number | null;
  refresh_error?: string | null;
  last_good_request_at?: string | number | null;
  drain?: { position: number; note: string; out_until?: string | number | null } | null;
  auth?: {
    account_id?: string;
    reauth_count_30d?: number;
    last_sign_in_at?: string | number | null;
    last_reauthenticated_at?: string | number | null;
    sign_in_required_count_30d?: number;
    access_token_expires_at?: string | number | null;
    last_refresh?: string | number | null;
    requires_sign_in?: boolean;
    sign_in_required_since?: string | number | null;
  } | null;
}

export interface ServiceTier {
  id: string;
  name: string;
  description?: string;
}

export interface CatalogModel {
  id: string;
  slug?: string;
  display_name?: string;
  service_tiers?: ServiceTier[] | null;
  enabled: boolean;
}

export interface Snapshot {
  accounts: Account[];
  models: Record<string, CatalogModel[]>;
  proxy_ok: boolean;
  /** Null until the hub's first pass over the accounts after a restart succeeds. */
  updated_at: number | null;
  passes_started?: number;
  passes_done?: number;
  auth_tracking_started_at?: number;
  model_revision?: string;
  trace_storage_ok?: boolean;
  hub_name?: string;
  ultrafast_models?: string[];
  speed_policy?: { configured: boolean; editable: boolean; ultrafast_fallback: boolean };
  display?: { show_fable: boolean };
}

export interface Stats {
  requests: number;
  errors: number;
  ultrafast: number;
  fallbacks: number;
  bytes: number;
}

export interface AuthEvent {
  id: number;
  occurred_at: number;
  observed_at?: number;
  account_id: string | null;
  provider: Provider;
  label: string;
  event: string;
  action: string;
  source?: string | null;
  expires_at?: number | null;
  detail?: {
    message?: string;
    code?: string;
    last_good_request_at?: number;
    signed_in_at?: number;
    last_refresh_at?: number;
    previous_sign_out_at?: number;
  } | null;
}

export interface SignInSession {
  id: string;
  status: 'wait' | 'ok' | 'expired' | 'cancelled' | 'error' | (string & {});
  provider: Provider;
  expires_at: number;
  expires_in?: number;
  account_id: string | null;
  action: 'reauth' | 'add';
  label: string;
  callback_received: boolean;
  native_attached?: boolean;
  native_error?: string;
  reason?: string;
  duplicate?: boolean;
  url?: string;
}
