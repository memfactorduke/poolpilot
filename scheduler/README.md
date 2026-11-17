# PoolPilot Codex tier scheduler

The macOS plugin adds an explicit credential policy for Codex speed requests to CLIProxyAPI v8. Ordinary requests keep using the proxy's native priority, retry and affinity behavior. The plugin leaves ordinary requests and optional unmanaged Fast requests untouched.

Build with the macOS Command Line Tools:

```sh
./build.sh
python3 test_scheduler.py
python3 smoke_plugin.py /absolute/path/to/cli-proxy-api
```

Place the built `poolpilot-tier.dylib` inside a dedicated plugins directory owned by the account running the proxy. Use the actual Mini paths in the proxy configuration, preserving existing plugin settings:

```yaml
plugins:
  enabled: true
  dir: /absolute/path/to/plugins
  configs:
    poolpilot-tier:
      enabled: true
      priority: 100
      policy_path: /absolute/path/to/private/tier-policy.json
```

Use the exact `id` string from `GET /v8/management/credentials` for the entitlement-verified Codex credential, not `auth_index`, a display label, an email address, an account hash, or a guessed ID. The management request stays on loopback. File-backed IDs normally match the auth JSON filename, but the management result is authoritative. This is important when two credentials share an email.

```json
{
  "ultrafast_auth_id": "exact-codex-credential-id",
  "ultrafast_fallback": true
}
```

The dashboard can maintain this file automatically when its configuration sets `tier_policy_path` to the same path. It then writes `ultrafast_auth_ids`, a list of every Ultrafast-entitled credential ID, and keeps `ultrafast_auth_id` set to the first entry for older plugin builds. The plugin accepts both keys. The highest-priority eligible candidate in the list wins, and list order breaks ties. It also writes `ultrafast_models`, which maps a credential ID to the models that credential may serve at Ultrafast. An entitlement can cover only some models: on 2026-11-17 the Pro seat's catalog offered Ultrafast for `gpt-6.2-sol` alone, and OpenAI serves an unentitled Ultrafast request at Standard without an error. Plugin 0.3.0 skips a listed credential for a model outside its entry. A credential without an entry, or a request without a model, keeps the all-models behavior.

Give the policy file mode 0600 and replace it atomically to update the rules. A missing or invalid policy rejects Ultrafast requests with HTTP 409. Confirm the credential is entitled with the actual provider account and a controlled upstream request. The `plan_type` label alone cannot distinguish the Pro pricing tiers. The launchd environment variable `POOLPILOT_TIER_POLICY` can supply the absolute path when a block-form `policy_path` is absent.

The C ABI scheduler gets candidates that passed the host's model, cooldown, pinned credential, and other eligibility checks. The plugin opts into seeing all ready priorities, which lets explicit Ultrafast requests select a verified credential in reserve. When that exact candidate is missing, the plugin falls back by default: it picks a Fast candidate (respecting `fast_auth_ids` when present, otherwise native selection), and the after-auth interceptor rewrites the body's `service_tier` from `ultrafast` to `priority`, or removes it when the chosen credential isn't in a restricted Fast list. Set `"ultrafast_fallback": false` in the policy to reject instead with HTTP 409. A policy without `ultrafast_auth_id` always rejects Ultrafast. The PoolPilot dashboard detects fallbacks from traces (requested `ultrafast`, upstream request at another tier) and reports each one.

The optional `fast_auth_ids` array can restrict the distinct Fast/`priority` speed to independently verified Codex credentials. Leave that field out to use native Fast selection. An empty list rejects managed Fast requests. When configured, the highest-priority eligible candidate wins and list order breaks ties.

CLIProxyAPI pins WebSocket conversations to their upstream credential. The after-auth interceptor checks each outbound turn, including turns in a Codex duplex stream, against its actual selected credential and the current body tier. If a conversation pinned to an incompatible account changes speed, the request fails explicitly, except that Ultrafast turns are downgraded to Fast while fallback is on. Open a new chat or reconnect with full context when changing speed across credentials. Do not add payload rules that inject a premium tier after selection.

The proxy prefers WebSocket-enabled Codex credentials in a downstream WebSocket session. Set the same WebSocket capability on primary and reserve credentials to preserve the priority order for standard requests.

This plugin requires a CLIProxyAPI build with native plugin support. Confirm it appears in loopback `GET /v8/management/plugins` before accepting premium requests.
