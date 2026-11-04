# PoolPilot

Private shared CLIProxyAPI hub, account dashboard, request traces, and a subpool-style native macOS menu.

## Add another Mac

Join the same Tailscale network and sign in to GitHub. Install Homebrew Python 3.15 and the Apple Command Line Tools if they are missing.

```sh
gh repo clone memfactorduke/poolpilot
cd poolpilot
/opt/homebrew/bin/python3 install-client.py \
  --hub https://YOUR-HUB.YOUR-TAILNET.ts.net:8319 \
  --key-file /absolute/path/to/inference-client-key
```

Use `--menu-only` to install the menu without changing Codex or Claude Code configuration. The installer preserves existing client settings in timestamped backups, installs the menu in `~/Applications`, and configures login startup. The key file is the hub's inference client key. Keep it out of Git. Provider OAuth credentials and the management key stay on the hub.

The menu includes account quotas, Compact/Full views, account actions, Open Web UI, Settings, and Quit. The account pool is the default web page. The web UI controls account sign-in and shared model availability.

## Reauthenticate an account

Click an account in the menu and choose **Reauthenticate…**. PoolPilot opens provider sign-in on this Mac and receives the localhost callback. The private dashboard relays it into the targeted OAuth session on the hub. The hub validates the original account and workspace and preserves the credential ID and operator settings.

The account pool also has **Reauthenticate…**. **Open PoolPilot** uses the installed native helper. **Sign in in browser** works without the helper. Complete provider sign-in, then paste the final localhost callback URL into the dialog. The local callback page may fail to load when the helper is absent. Close the dialog to cancel. Sessions expire after about five minutes. Success requires the proxy to report both persistence and adoption under the original credential ID.

Codex reauthentication passes the account's email and workspace to OpenAI sign-in, as native Codex workspace login does. A browser already signed in to another pool account is then steered to the right one. Adding a Codex account asks OpenAI for a fresh sign-in. If an add signs in to an account that is already pooled, the dialog names that account and reports that its sign-in was refreshed. When the result is a wrong account, a declined consent, or a failed save, the dialog says which. If PoolPilot does not open within a few seconds, or its callback port is in use (for example by `codex login`), the dialog switches to the browser path in the same session. The native helper keeps waiting through brief network or hub interruptions. Closing the dialog after the provider has answered lets the hub finish saving. The account list refreshes as soon as a sign-in completes.

## Sign-in history

The **Sign-ins** page records account sign-in attempts, successful reauthentications, cancellations, expired sign-in windows, and sessions interrupted by a dashboard restart. The hub checks active sessions even when the browser closes. Account cards show the last successful sign-in and a rolling 30-day reauthentication count.

The hub also observes access-token expiry, token refresh timestamps, and transitions into or out of a sign-in-required state. A token expiring can be followed by automatic renewal. The history distinguishes that event from a proxy request for human reauthentication. Provider-reported timestamps are shown alongside their observation time when they differ. Tracking starts when this version is deployed and cannot reconstruct earlier events.

Events persist in `auth-history.sqlite3` inside the private dashboard state directory. The log contains opaque account handles, account labels, event types, and times. OAuth URLs, state values, callback codes, and provider tokens are excluded. The sign-in dialog and native helper attach to the same owner-scoped session, which lets the web UI show progress and confirm readiness automatically. The native helper captures the localhost callback in the usual browser. The browser-only fallback accepts the final localhost URL when the helper is unavailable.

## Add accounts and choose models

Choose **Add account** in the account pool, select Codex or Claude, and enter a recognizable name. Sign in through the native helper or browser callback flow. The credential is stored and adopted on the hub. An existing account keeps its operator settings and name. New names persist in the dashboard state directory.

The **Models** page shows the full discovered inventory, including disabled entries. Each switch changes the proxy's persisted OAuth exclusions. Connected devices share this catalog through the inference API and the Codex desktop catalog endpoint. Running Codex app-servers refetch the catalog about every five minutes; restart the client to apply a change immediately. Existing conversations retain their selected model until a new request applies the hub's current routing configuration.

Codex clients that use `model_catalog_url` have no bundled fallback catalog. An error or an empty response leaves the model picker empty until the next successful refresh. The hub therefore keeps the last catalog it built from a loaded inventory in `codex-catalog.json` inside the dashboard state directory. It serves that copy while the dashboard starts or the proxy is briefly unavailable.

New installations enable the chat models in capability order: Astra, Sol, Terra, Luna. They disable GPT 6 Sol, the three GPT 5.6 chat models, and Claude Fable 5/5.1. Image generation and the internal review model retain their existing availability. Newly discovered entries follow the current exclusion rules, including the GPT 5.6 and Claude Fable family rules. Later restarts preserve operator changes. Concurrent configuration edits use the proxy's ETag and reject stale changes.

Codex desktop requires an existing ChatGPT login to show its native Fast and Ultrafast controls. The managed provider preserves that login with `requires_openai_auth = true` and sends the separate PoolPilot inference key using `experimental_bearer_token`. Both catalog and inference requests use the PoolPilot key. The local ChatGPT token is never sent to the hub. Provider OAuth credentials remain on the hub. The client key is stored in the private Codex configuration as well as the private PoolPilot key file; keep both out of Git. Command authentication hides the desktop speed controls and must not be combined with this configuration.

Codex treats a provider bearer token as API-key authentication. For API-key providers, remote catalog discovery depends on the `api_key_model_discovery` feature. Codex desktop overrides that feature at runtime from its own staged rollout. When the rollout is off for an account, the desktop picker shows no models at all. The installer therefore sets `api_key_model_discovery = true` under `[features]` in `config.toml` and the PoolPilot profile. An explicit config entry takes precedence over the desktop's runtime value. Re-run `install-client.py` (or `install-clients.py`) on each Mac, then quit and reopen Codex.

## Hub deployment and upstream

`proxy/upstream.json` pins the exact upstream commit and archive checksum. `proxy/build.sh` downloads it, verifies the archive, applies our three patches, and builds the proxy with Go 1.26 or newer. `scheduler/build.sh` builds the separate macOS tier scheduler plugin. The scheduler selects only the entitlement-verified credential for Ultrafast and rejects incompatible pinned turns.

The dashboard runs `python3 dashboard.py /absolute/private/path/dashboard.json` on loopback. Start from `config.example.json`, fill in private file paths and authorized Tailscale users, and keep the real configuration outside this checkout. Publish only the private dashboard and inference ports through Tailscale Serve. ClickHouse and the management API stay local. Dashboard-only updates can replace application files and restart the dashboard. This version also requires the rebuilt proxy for new Claude account sign-in outcome reporting. Restart inference after replacing that binary.

The dashboard account metadata accepts `label`, `plan`, and `weight` per canonical credential filename. The native menu reads those values from the hub, so every client uses the same account roster and quota weights. Without configured values, Codex plans come from the account's sign-in, and the hub reads each Claude account's plan every six hours from the same profile Claude Code uses. Weights follow each plan's weekly allowance, because the headline is weekly: Claude Pro 1×, Max 5× and Ultra 10× (Ultra was Max 20x, a name that described its five-hour window); Codex Plus and standard Business 1×, Pro $100 and premium Business 10×, Pro $200 20× and Pro $500 50×. On October 29, 2026 OpenAI doubled Pro $100, Pro $500 and premium Business and cancelled its planned cut of Pro $200 to 10×. OpenAI does not publish its multiples, so the Codex values follow public reports. A `weight` in the account metadata overrides the plan's value. The menu gives an account of still-unknown size the typical size of the others, so the pool percentage always shows.

An account the proxy has rate-limited or put on backoff shows as cooling down, with the time it returns, and keeps refreshing its usage. Only an account whose sign-in ended asks for a re-login.

## Routing

Session affinity binds a provider, session identity, and model to an account. The deployed hub uses a sliding one-hour TTL. Healthy bindings retain their account. The default `any` rebind policy can select another account after a credential-attributed failure. Actual upstream WebSocket continuations are also credential-pinned. A model change, expired binding, failed account, or client that omits a stable session ID can produce a different selection.

## Verification

```sh
/opt/homebrew/bin/python3 -m unittest discover
node test_browser_reauth.cjs web/app.js
./scheduler/build.sh
python3 scheduler/test_scheduler.py
```

Tests exercise model persistence, concurrent edits, disabled-model discovery, account creation, targeted sessions, owner isolation, callback validation, retries, expiry, adoption, and the real local HTTP callback receiver. Live provider consent still requires signing in to the intended account.

Full traces up to 32 MiB are ingested into ClickHouse. Oversized traces are reported as deferred and stay unacknowledged in the existing disk spool, subject to its retention policy. The November 4 paired FD_MF throughput check measured faster generation for requested Ultrafast on Sol and Astra even while both response tiers reported `default`. Sol and Astra are speed tiers of their existing model entries.

## Ultrafast detection

The hub detects Ultrafast per Codex account and offers it only while an enabled account can serve it. Every 30 minutes the dashboard reads each signed-in account's own upstream Codex catalog through the proxy. A model whose catalog lists an `ultrafast` service tier is entitled, and its native tier label and description are reused. When the catalog has no such tier, a plan that includes Ultrafast (currently `promax`) entitles the models listed in the hub configuration's `ultrafast_models`. An account's `ultrafast` metadata value overrides detection: `true` grants the configured models and `false` removes Ultrafast from that account. The account card shows which evidence applied.

Set `tier_policy_path` in the dashboard configuration to the scheduler plugin's `policy_path`. The dashboard then writes `ultrafast_auth_ids` with every entitled credential, highest priority first, and preserves the other policy keys. The legacy `ultrafast_auth_id` key is kept for older plugin builds. Without `tier_policy_path`, maintain the policy file by hand.

## Third-party code

CLIProxyAPI is MIT licensed. Its license is in `proxy/UPSTREAM-LICENSE`. The original subpool UI renderer and Claude UI extension are vendored under `menu/vendor`, including their PolyForm Noncommercial license and notice. Preserve those files when redistributing or updating the application. Other PoolPilot code is private project code.
