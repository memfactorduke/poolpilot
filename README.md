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

The menu includes account quotas, Compact/Full views, account actions, Open Web UI, Settings, and Quit. The menu bar item shows each pool's own mark, taken from the ChatGPT (Codex) and Claude apps on that Mac. A Mac without one of those apps shows a plain drawn glyph for that pool. The account pool is the default web page. The web UI controls account sign-in and shared model availability.

## Web dashboard

The header carries one health indicator: the hub's name and its open issues, which list every problem with its fix (a bottom sheet on a phone). Red means something is broken or needs you (an account signed out or unavailable, errors above 2%), amber means degraded (an account at its limit, requests that ran slower than asked), on every page. The **Pool** page says whether the hub is online and when it last routed a request. Critical problems (a pool with no working account, an unreachable hub) get a banner; otherwise accounts that need sign-in share one row with a single sign-in button. Pool cards show each pool's remaining quota with the menu's weighting (a signed-out account's quota is unknown, so it isn't shown or counted until it signs in again), how many regular accounts are ready, and the next account to refill. Below them is a routing diagram: every account on the left, the hub in the middle, and the devices and apps that sent requests on the right; the hub and devices stay beside the accounts as you scroll. Each account is one row with its quota windows under the group's column labels (5 h, Week, Fable), or a second line saying it needs sign-in, is unavailable, is at its limit and when it's back, or is held out by the hub on purpose and why, which raises no issue; an account at its limit with a banked or Fable reset says "Reset available". Accent lines carry traffic, with weight showing each account's share of its own pool's traffic in the last hour or 24 hours; idle, reserve and at-limit lines merge into one trunk per provider before the hub, and each app's line leaves the hub from the row of the provider it used. The legend under the diagram names every line: traffic, idle, reserve or held out (dotted), at limit (dashed), and signed out or unavailable (a short stub). Hover a line for its share, or a hub row to see which account took the last request. Select an account to inspect its quota windows, token expiry, traffic, models, resets, sign-in activity and actions; its footer offers the one action its state calls for (sign in, use a reset, resume), with History and the rest under More. The Fable weekly limit switch is in any Claude account's inspector.

**Models** shows one table per provider, with each model's switch and the accounts that offer it; models that are off fold away under each table, accounts that can't serve right now are dimmed with their state in the column header, only speeds beyond Standard are tagged, and the availability most models share is stated once in the table's header. One legend below the tables explains every speed tag and account mark. An Ultrafast seat that OpenAI isn't delivering to shows a struck-through bolt, and a model whose Ultrafast has no working seat is tagged "Ultrafast → Fast" (or "rejected" with fallback off). **Sign-ins** adds a timeline per account, from tracking start or the last seven days, where routine token updates are small grey dots, above an event list filtered by an account menu, where each token renewal is one row; when there are no sign-in events to list, it shows the latest token renewals. **Traces** opens with the token rate over the last five minutes, the last hour's requests, and how often requests didn't run as asked (with how much of that was Ultrafast running as Fast), over a requests-per-minute strip. Token burn by window and speed by model fold away below it, then come the request list, live updates and a payload viewer split into trace sections.

Devices come from the `X-Forwarded-For` address that Tailscale Serve adds, named with `tailscale status --json` on the hub. Every device the hub has seen is saved in `devices.json` in the state directory, so traces keep their machine names after a device leaves the tailnet or while Tailscale is unavailable. Apps come from the request's `User-Agent`. Both are recorded at ingestion, so traces captured before this version appear as earlier requests. Set `device_names` in the dashboard configuration to rename a tailnet address, or `local` for requests made on the hub itself. Set `tailscale_cli` if the Tailscale binary is not on `PATH` or in `/Applications/Tailscale.app`. `/api/routing?window=1h|24h` serves the diagram's aggregates.

## Reauthenticate an account

Click an account in the menu and choose **Reauthenticate…**. PoolPilot opens provider sign-in on this Mac and receives the localhost callback. The private dashboard relays it into the targeted OAuth session on the hub. The hub validates the original account and workspace and preserves the credential ID and operator settings.

The account pool also has **Reauthenticate…**. **Open PoolPilot** uses the installed native helper. **Sign in in browser** works without the helper. Complete provider sign-in, then paste the final localhost callback URL into the dialog. The local callback page may fail to load when the helper is absent. Close the dialog to cancel. Sessions expire after about five minutes. Success requires the proxy to report both persistence and adoption under the original credential ID.

Codex reauthentication passes the account's email and workspace to OpenAI sign-in, as native Codex workspace login does. A browser already signed in to another pool account is then steered to the right one. Adding a Codex account asks OpenAI for a fresh sign-in. If an add signs in to an account that is already pooled, the dialog names that account and reports that its sign-in was refreshed. When the result is a wrong account, a declined consent, or a failed save, the dialog says which. If PoolPilot does not open within a few seconds, or its callback port is in use (for example by `codex login`), the dialog switches to the browser path in the same session. The native helper keeps waiting through brief network or hub interruptions. Closing the dialog after the provider has answered lets the hub finish saving. The account list refreshes as soon as a sign-in completes.

## Fable weekly limit

Claude plans cap Fable with a weekly limit of its own, apart from the account's weekly limit. The hub reads it from the same usage reply as the other windows (the `weekly_scoped` row Anthropic names "Fable") and lists it as each Claude account's `Fable` quota. The web UI shows it in each Claude account's row on the diagram, on the Claude pool card, and in the inspector. The menu shows it under each account and under the serving account. A spent Fable limit stops only Fable, so it never marks an account as at its limit.

**Show the Fable weekly limit** in any Claude account's inspector on the web, or in the menu's Settings, hides it everywhere. It's one setting on the hub (`display.json` in the state directory, `POST /api/display {"show_fable": false}`) and is on until it's turned off.

## Use a banked reset

Some ChatGPT plans give an account free usage resets, and Anthropic gives Claude plans free limit resets. A reset sets the account's weekly and 5-hour limits back to full right away. The hub checks each signed-in Codex and Claude account's banked resets every 10 minutes. It shows only the count and the soonest expiry; credit and grant IDs stay on the hub.

For Claude, the resets that count are the ones that clear the weekly limit: full resets (5-hour and weekly) and weekly resets. Session resets only clear the 5-hour window, which refills on its own, so the hub leaves them for Claude Code and claude.ai. Fable resets are counted separately (see below). Anthropic offers resets only to Claude Code, so the hub reads and claims them with Claude Code's User-Agent (`CLAUDE_CLIENT_VERSION` in `dashboard.py`). If a claim fails with `ineligible: cli_version`, raise that version.

In the web UI, the inspector shows a Codex or Claude account's banked resets, and an account at its limit with one says **Reset available** on the diagram. Select the account and choose **Use reset**, then **Confirm** within five seconds. In the menu, the count appears next to the account, and turns blue when the account is out. Click the account and choose **Use banked reset…**.

For Codex, the hub redeems the credit that expires soonest. For Claude, it claims the full reset Anthropic lists as next, or else the one that expires soonest. A retry after a dropped connection reuses the same request ID, so one click can't spend two resets. After a successful reset, the hub clears the proxy's cooldown for the account and reads its quota again. When ChatGPT or Claude reports that the account doesn't need a reset, or Claude is in its cooldown between resets, the reset is kept and the action says so. PoolPilot never buys a reset. Each attempt is logged to `resets.jsonl` in the dashboard state directory. `POST /api/accounts/<id>/reset` does the same for scripts on an authorized device.

### Fable resets

Anthropic also gives Team Premium and Max seats **Fable resets**. A Fable reset refills the Fable weekly limit and returns what Fable used this week to the weekly limit; the weekly reset day doesn't move. On Team seats it also clears the 5-hour window. The hub counts them apart from regular resets, and a regular reset never spends one. In the web UI, the inspector shows each Claude account's Fable resets, and an account at its limit that a reset would help says **Reset available** on the diagram. The inspector says what one would refill now, and **Use Fable reset** asks for a second click to confirm. In the menu, choose **Use Fable reset…**. Before claiming, the hub reads Anthropic's live figures, and it keeps the reset when there's nothing for it to refill, such as no Fable used this week. Scripts send `{"kind": "fable"}` to `POST /api/accounts/<id>/reset`.

## T3 Code usage page

T3 Code's usage page can show every pool account with its quota bars and banked Codex resets. In T3 Code, open Settings → Providers, add a usage limit source of type CLI Proxy, and enter:
- **URL:** the dashboard's public URL followed by `/t3`, for example `https://YOUR-HUB.YOUR-TAILNET.ts.net:8319/t3`
- **Management key:** the contents of the file `usage_source_key_file` names in the hub configuration

T3 Code speaks the CLIProxyAPI management API. The hub answers only the calls T3 makes: `auth-files`, `auth-files/models` and `api-call`, from the usage and model lists it already reads every five minutes. The model lists let T3 show a thread only the accounts that serve its model. T3 never reaches OpenAI or Anthropic through it, and no account token or credit ID leaves the hub. Accounts appear under their PoolPilot names. An account that needs a new sign-in shows as unreadable. Claude banked resets don't show, because T3 reads resets only for Codex accounts.

**Use reset** on a Codex account in T3 redeems through the hub, exactly like the web UI's button. If the account's reset count changed since T3 last read it, the click is refused instead of spending another reset. The usage-source key therefore grants reset redemption as well as reads. Keep it out of client machines' shared key files. Without `usage_source_key_file`, the `/t3/` paths answer 401.

## Sign-in history

The **Sign-ins** page records account sign-in attempts, successful reauthentications, cancellations, expired sign-in windows, and sessions interrupted by a dashboard restart. The hub checks active sessions even when the browser closes. Account cards show the last successful sign-in and a rolling 30-day reauthentication count.

The hub also observes access-token expiry, token refresh timestamps, and transitions into or out of a sign-in-required state. A token expiring can be followed by automatic renewal. The history distinguishes that event from a proxy request for human reauthentication. Provider-reported timestamps are shown alongside their observation time when they differ. Tracking starts when this version is deployed and cannot reconstruct earlier events.

Events persist in `auth-history.sqlite3` inside the private dashboard state directory. The log contains opaque account handles, account labels, event types, and times. OAuth URLs, state values, callback codes, and provider tokens are excluded. The sign-in dialog and native helper attach to the same owner-scoped session, which lets the web UI show progress and confirm readiness automatically. The native helper captures the localhost callback in the usual browser. The browser-only fallback accepts the final localhost URL when the helper is unavailable.

## Add accounts and choose models

Choose **Add account** in the account pool, select Codex or Claude, and enter a recognizable name. Sign in through the native helper or browser callback flow. The credential is stored and adopted on the hub. An existing account keeps its operator settings and name. New names persist in the dashboard state directory.

The **Models** page shows the full discovered inventory, including disabled entries. Each switch changes the proxy's persisted OAuth exclusions. Connected devices share this catalog through the inference API and the Codex desktop catalog endpoint. Running Codex app-servers refetch the catalog about every five minutes; restart the client to apply a change immediately. Existing conversations retain their selected model until a new request applies the hub's current routing configuration.

The proxy lists and routes only the models in its own catalogs, which come from router-for-me/models and can trail a provider release by days. GPT 6.2 Astra and Sol were missing from them on 2026-11-17 although every account's live catalog offered them. `proxy/catalog_overlay.py` fills missing Claude 5.6 definitions and merges one account's live `backend-api/codex/models` response into the upstream catalogs. The hub's proxy configuration points at the resulting files:

```yaml
models:
    catalog: /absolute/path/to/catalog/models.json
    codex-catalog: /absolute/path/to/catalog/codex_client_models.json
```

The proxy rereads those files every three hours and on a configuration reload. The dashboard also requests a refresh every two minutes by default. Both read the same pinned files, so refreshing alone cannot pick up new upstream models. Rebuild the files after a provider release and check the resulting model list before deploying it.

### Claude model routing in T3 Code

T3 can offer a new model before PoolPilot can route it. On December 21, 2026, [Opus 5.6 and Sonnet 5.6](https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6) appeared in T3 and Claude Code while both the pinned and upstream proxy catalogs still ended at 5.5. The overlay supplies each missing ID until the upstream catalog includes it. Both models require thinking. Keep the existing 5.5 routes separate.

For a 400 `unknown provider for model` with no provider or account in the trace, check the exact ID against the hub's `models.json`, the Models page and the account's enabled models. After replacing the catalog, call `POST /v8/management/routing/model-definitions/refresh` locally on the hub. This reloads model definitions without restarting inference. Verify a normal Claude Code turn with the full ID and check the returned model in the trace.

### Persistent mode in T3 Code

Select GPT-6.3 Astra and choose Persistent in the reasoning picker. CLIProxyAPI 8.0.67 filters this option out of the client catalog even when the source catalog lists it. PoolPilot restores it on `/codex/models` for Codex 0.177.0 or newer when Astra has Persistent instructions and a positive turn budget. The default effort and speed stay unchanged.

To verify the picker, run `codex debug models` against the configured provider and check Astra’s `supported_reasoning_levels`. For inference, [Codex translates Persistent](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/protocol/src/openai_models/reasoning_effort.rs) to `reasoning.effort="disabled"` and supplies the instructions. Sending the literal string `persistent` to the Responses endpoint fails. After upgrading the [proxy’s mode support](https://github.com/router-for-me/CLIProxyAPI/pull/9023), check both the proxy’s own catalog and a native Codex turn before retiring the dashboard workaround.

### Catalog availability

Codex clients that use `model_catalog_url` have no bundled fallback catalog. An error or an empty response leaves the model picker empty until the next successful refresh. The hub therefore keeps the last catalog it built from a loaded inventory in `codex-catalog.json` inside the dashboard state directory. It serves that copy while the dashboard starts or the proxy is briefly unavailable.

New installations enable the chat models in capability order: GPT 6.3 Astra, GPT 6.2 Astra and Sol, then GPT 6 Astra, GPT 6.1 Sol, Terra and Luna. They disable GPT 6 Sol, the three GPT 5.6 chat models, and Claude Fable 5/5.1. Image generation and the internal review model retain their existing availability. Newly discovered entries follow the current exclusion rules, including the GPT 5.6 and Claude Fable family rules. Later restarts preserve operator changes. Concurrent configuration edits use the proxy's ETag and reject stale changes.

The managed provider sends the PoolPilot inference key using `experimental_bearer_token`. Both catalog and inference requests use the PoolPilot key. Provider OAuth credentials remain on the hub. The client key is stored in the private Codex configuration as well as the private PoolPilot key file; keep both out of Git. Command authentication hides the desktop speed controls and must not be combined with this configuration.

`--chatgpt-login` (on `install-client.py` or `install-clients.py`) decides whether Codex also needs this Mac's own ChatGPT sign-in:

- `use` (the default on a first install) sets `requires_openai_auth = true`. Codex desktop then shows its native Fast and Ultrafast picker, and Codex offers its built-in `image_gen` tool. The local ChatGPT token is never sent to the hub, but Codex refreshes it, so the Mac needs a working `codex login`. Once that sign-in is revoked, `account/read` fails with "Your access token could not be refreshed", which stops T3 Code's Codex provider, even though inference through the hub still works.
- `skip` sets `requires_openai_auth = false`. Codex never reads or refreshes a ChatGPT sign-in, so it needs no `codex login`. The Codex CLI and T3 Code still send the configured `service_tier` (`priority` for Fast, `ultrafast`), and the catalog still lists each model's tiers. The Codex desktop app doesn't: it hides its speed picker, ignores `service_tier` in `config.toml`, and sends every request at Standard. Codex also hides `image_gen`. So the installer refuses `--chatgpt-login skip` on a Mac with the Codex desktop app unless you add `--allow-desktop-standard`, and warns when a kept `skip` choice leaves the desktop at Standard.

A rerun without the flag keeps the installed choice. Reinstalling also keeps tables Codex appended inside the managed block, such as `[hooks.state]` hook trust, and settings you added to `[model_providers.poolpilot]` such as `stream_max_retries`, whether they sit inside the block or right after its END line. If it can't carry one over, it says which and stops before changing anything. Don't copy a pool account's ChatGPT sign-in into a client's `~/.codex/auth.json`: the client and the hub would then refresh one rotating refresh token, and the first refresh signs the other out.

Codex treats a provider bearer token as API-key authentication. For API-key providers, remote catalog discovery depends on the `api_key_model_discovery` feature. Codex desktop overrides that feature at runtime from its own staged rollout. When the rollout is off for an account, the desktop picker shows no models at all. The installer therefore sets `api_key_model_discovery = true` under `[features]` in `config.toml` and the PoolPilot profile. An explicit config entry takes precedence over the desktop's runtime value. Re-run `install-client.py` (or `install-clients.py`) on each Mac, then quit and reopen Codex.

## Hub deployment and upstream

`proxy/upstream.json` pins the exact upstream commit and archive checksum. `proxy/build.sh` downloads it, verifies the archive, applies the PoolPilot patches, and builds the proxy with Go 1.26 or newer. `scheduler/build.sh` builds the separate macOS tier scheduler plugin. The scheduler sends Ultrafast only to the entitlement-verified credential. When that credential can't take a request, it runs the request as Fast on another account by default; see [Speed fallback](#speed-fallback).

The dashboard runs `python3 dashboard.py /absolute/private/path/dashboard.json` on loopback. Start from `config.example.json`, fill in private file paths and authorized Tailscale users, and keep the real configuration outside this checkout. Publish only the private dashboard and inference ports through Tailscale Serve. ClickHouse and the management API stay local. Dashboard-only updates can replace application files and restart the dashboard. This version also requires the rebuilt proxy for new Claude account sign-in outcome reporting. Restart inference after replacing that binary.

The dashboard account metadata accepts `label`, `plan`, and `weight` per canonical credential filename. The native menu reads those values from the hub, so every client uses the same account roster and quota weights. Plans are read from the provider and kept current, because they change: each Codex account's plan comes from its usage reply, read every five minutes, and then from its sign-in token, and the hub reads each Claude account's plan every six hours from the same profile Claude Code uses. A `plan` in the account metadata applies only when the provider names no plan the hub knows the weight of, so a plan set by hand can't go stale. A change is logged as `Codex plan: <account> reads <plan>, was <plan>`. Weights follow each plan's weekly allowance, because the headline is weekly: Claude Pro 1×, Max 5× and Ultra 10× (Ultra was Max 20x, a name that described its five-hour window), Team Standard 1.25× and Team Premium 6.25× (Anthropic publishes only the per-session multiple for Team seats); Codex Plus and standard Business 1×, Pro $100 and premium Business 10×, Pro $200 20× and Pro $500 50×. On October 29, 2026 OpenAI doubled Pro $100, Pro $500 and premium Business and cancelled its planned cut of Pro $200 to 10×. OpenAI does not publish its multiples, so the Codex values follow public reports. A `weight` in the account metadata overrides the plan's value. The menu gives an account of still-unknown size the typical size of the others, so the pool percentage always shows.

## Claude inference credentials

PoolPilot accepts Claude subscription credentials only for verified Claude Code or T3 request shapes. Raw scripts, SDK calls, and OpenAI-compatible callers that copy a Claude Code header are rejected at inference dispatch. Applications that need general Claude access must use an Anthropic Console key under `api-keys.claude`, or call Claude Code directly. [Anthropic credential policy](https://code.claude.com/docs/en/legal-and-compliance)

## Codex inference credentials

PoolPilot's pinned proxy build permits a Codex OAuth credential to answer only requests identified as Codex CLI or desktop, T3 Code, or Claude Code. Python, curl, generic OpenAI SDKs, and requests without a product User-Agent receive a local HTTP 403 before the provider is contacted. A Codex API-key credential remains available to scripts. This is enforced during credential selection and again in HTTP, streaming, WebSocket, image, compact, token-count, Home, and raw request paths. Reloading credentials cannot turn the rule off because the build sets it at link time.

## Rotate the shared client key

The inference key is held by the proxy, the dashboard, and every legitimate client. Rotate it with a short overlap so a client cannot be stranded:

1. On the Mini, create a new random key in the private deployment directory and set its mode to `0600`. Never put it in this checkout or a command log.
2. Add the new key to the proxy's private `api-keys` list while the old key remains, then restart inference. Keep the dashboard on the old key during this overlap.
3. Copy the new key to each legitimate client only. The current live inventory is OpenClaw's Mac mini, Mem's Mac Studio, and Contabo for T3 Code or Claude Code. On a Mac, use `install-client.py --hub https://openclaws-mac-mini.tailc90c8f.ts.net:8319 --key-file <private-key> --chatgpt-login use` when it keeps its ChatGPT sign-in, or `skip` where the desktop-standard tradeoff is intentional. The installer backs up and atomically rewrites the Codex and Claude Code settings. In T3 Code, replace the CLI Proxy provider key in Settings and restart its provider. Update a standalone Claude Code environment with the same new key through its normal local settings path.
4. Confirm `/v1/models` with the new key, then confirm the dashboard's catalog and a normal request from each client. Do not send a probe through an OAuth account or use a raw script as the request.
5. Change the dashboard's private `client_key_file` to the new key and restart the dashboard. Remove the old key from the proxy only after the live routing page shows no client still using it, then retire every old client copy.

Keep the-satellite, mems-macbook-air, and the-satellite-2 out of this rotation. They are excluded from the live inventory even if they return to the tailnet later.

The proxy build excludes subscription OAuth credentials and setup tokens from model routing and rejects them at dispatch. It limits management forwarding for subscription credentials to Anthropic's profile, usage, and reset endpoints. Resuming a subscription credential or reloading the config cannot enable inference.

During the December 17 incident, the live hub received standard Python API calls and presented them upstream as Claude Code while authenticating with subscription credentials. For an immediate cutoff on an older build, pause all Claude subscription credentials and verify the persisted state. After installing the current build, check that Claude requests fail locally even with a test subscription credential enabled. Check Messages, Responses, streaming and a successful request to a supported provider. Use fake credentials and a local upstream for regression tests.

## Pause an account

Pause takes an account out of the pool until you resume it. Reserve accounts still take work when every regular account is out, until they reach the reserve limit below; a paused account never takes any. Select the account in the web UI and choose **Pause**, or click it in the menu and choose **Pause**. **Resume** puts it back where it was, regular or reserve.

Pausing disables the credential on the proxy, so the setting survives a restart. Pausing a Claude account the hub is holding out to avoid extra usage hands that switch to you: the hub won't put it back in rotation, and on resume it joins the drain plan again. A paused account stays listed, under **Paused** in the web UI and with a Paused pill in the menu. Its quota and token keep refreshing, but it isn't counted in the pool's remaining quota. Paused accounts raise no sign-in or unavailable issues. If every Codex or Claude account is paused, the event feed reports that pool as down. A paused Ultrafast account stays in the scheduler's list, which skips it, so Ultrafast requests run as Fast elsewhere instead of being rejected. Paused accounts also drop out of the Ultrafast tier in the Codex catalog. `POST /api/accounts/<id>/pause` with `{"paused": true}` or `{"paused": false}` does the same for scripts on an authorized device.

The menu shows **Out** when a session or weekly allowance is spent and **Cooling down** when the proxy is waiting to retry an account with quota left. The hub keeps checking usage. If Codex starts a new week early, the next successful usage read can release the old weekly hold without spending a banked reset. The hub checks the workspace, the old weekly deadline, and OpenAI's confirmation that usage is allowed and every reported plan window is full. It leaves other cooldowns and pauses alone.

## Speed fallback

When an Ultrafast account is in a cooldown or unavailable, an Ultrafast request runs as Fast on another Codex account instead of failing. The scheduler plugin rewrites that request's `service_tier` to `priority`, or removes it if a restricted `fast_auth_ids` list doesn't include the chosen account. Ultrafast WebSocket turns pinned to an ordinary account are downgraded the same way.

Fallbacks aren't silent. Each one is tagged in Traces, raised as a Pool issue, and published on the event feed. To make Ultrafast fail instead, set the Models page control "When <account> can't take an Ultrafast request" to **Reject**. That writes `"ultrafast_fallback": false` to the plugin's policy file, and the plugin reads the file on every request. The dashboard needs `tier_policy_path` set to the policy path from the plugin configuration (the same setting that publishes detected Ultrafast accounts), and write access to that file. A missing or incomplete policy still rejects every Ultrafast request.

Keep the proxy's transient-error cooldown short. After a 408, 5xx or "servers are currently overloaded" response, CLIProxyAPI rests the account for 60 seconds by default. When there is only one Ultrafast account, a single upstream overload would send every Ultrafast request to Fast for that full minute. The hub's proxy configuration sets this under `routing`:

```yaml
routing:
    cooldown:
        transient-error-cooldown-seconds: 5
```

The proxy reloads this setting without a restart. A `Retry-After` hint from upstream still takes precedence, and quota limits keep their own backoff.

## Overloaded refusals

OpenAI sometimes refuses a Codex request with "Our servers are currently overloaded" (the Codex app shows "Selected model is at capacity"). The refusal arrives inside a normal reply, about half a second after the reply opens. By default the proxy has already started relaying that reply, so all it can do is close the connection: Codex shows "stream disconnected before completion" and retries. When an account is refused often, a turn can use up all of Codex's retries.

The hub's proxy configuration holds back a reply's opening frames until output starts. A refusal that arrives in that window moves the request to another account, and the client never sees it:

```yaml
upstream:
    codex:
        stream-bootstrap-buffering: true
        stream-bootstrap-timeout: "20s"
```

The proxy tries each Codex account once, then each once more after the transient-error cooldown, before the client gets an error. The thread stays on the account that answered, as it does after any failure, so the prompt cache is used the same way with or without the setting. The timeout stops the hold 20 seconds after OpenAI starts replying, so a slow reasoning turn isn't kept silent; without it the proxy can hold a reply's opening for several minutes. An Ultrafast request refused on the Ultrafast account runs as Fast on another account, the same as under [Speed fallback](#speed-fallback).

The proxy reloads both settings without a restart, and running turns continue. Each refusal the proxy absorbs is logged as `upstream execution failed: provider=codex` with status 503. A trace file whose name starts with `error-` means the client saw the failure. A reply that breaks off after output has started still reaches the client as an error, because it can't be replayed on another account.

## Served as requested

The Traces page reports what share of requests in the last 7 and 30 days didn't run as asked. A request counts when the hub sent it upstream at a different speed, model or reasoning effort than the client asked for, for example an Ultrafast turn that ran as Fast. Each WebSocket turn is one request. A retry counts once per turn. Standard, `default` and `auto` are the same speed. A field the client left out isn't compared. Requests that never reached a provider aren't counted. A third tile shows the share of Ultrafast requests that ran as Fast. `GET /api/stats` and the event feed return the same numbers as `request_fidelity`, with a relayable `message` per window. The MCP `poolpilot_status` tool reads them out.

The counts come from turn columns that trace ingestion fills in, so they cover only as far back as traces go. The 30-day tile says when that history starts. To add the columns to a hub created before them, stop the dashboard. Then, as the ClickHouse admin, add the columns to `traces` and `trace_metadata`, and recreate `trace_metadata_mv`; the statements are in `clickhouse/trace_metadata.sql`. Start the dashboard, then fill in older traces:

```sh
python3 dashboard.py /absolute/private/path/dashboard.json --fidelity-backfill \
  | docker exec -i poolpilot-clickhouse clickhouse-client --query "INSERT INTO poolpilot.trace_metadata FORMAT JSONEachRow"
docker exec poolpilot-clickhouse clickhouse-client --query "OPTIMIZE TABLE poolpilot.trace_metadata FINAL"
```

The backfill rewrites only the narrow `trace_metadata` rows, keeping each row's ingestion time, so the event feed doesn't deliver old events again. Rerun it after any backfill of `trace_metadata` from `traces`.

## Speed by model

The Traces page has a "Speed by model" table: output tokens per second for each model and requested speed. The measured rate is what shows whether a speed was delivered. Don't trust the provider's own label: OpenAI reports `service_tier: "default"` even for Ultrafast responses that streamed at 300+ tokens/s. `turn_speeds` still records that label as `served_speed`, along with Anthropic's `usage.speed`.

Every completed turn is saved to `turn_speeds`, one row per turn: model, account, asked and served speed, input, cached input, output and reasoning tokens, time to first output, generation time and total time. WebSocket traces timestamp every event, so their rate is output tokens over the time from first output to completion. HTTP traces record only when the request started and when its trace file was written, so their rate is end to end, marked `*`. Rates are token-weighted over timed turns of at least 50 tokens. `GET /api/stats` and the event feed return them as `speeds`, each group with a relayable `message`. The MCP `poolpilot_status` tool reads them out.

The dashboard creates `turn_speeds` itself, and adds columns introduced later, once its ClickHouse user has the grant in `clickhouse/trace_metadata.sql`. A turn that fails to save never holds up its trace. To record traces stored before the table existed (WebSocket ones with their timing, HTTP ones untimed):

```sh
python3 dashboard.py /absolute/private/path/dashboard.json --speed-backfill
```

## Token burn

The Traces page has a "Token burn" section (folded under the overview): average tokens a day over the last hour, 24 hours, 7 days and 30 days. Each figure is the window's tokens divided by the time it covers. The hour is extrapolated to a day (× 24). A window that reaches back before the first recorded turn is averaged over the time since that turn, never over empty days before the hub existed, and the card says so ("since setup, 3 days"). A hub less than an hour old is averaged over one hour, so a single early turn can't produce a huge daily figure.

The figures come from `turn_speeds` (see [Speed by model](#speed-by-model)), which records every completed turn on both providers with its input, cached input, output and reasoning tokens. The headline is input plus output; each window also shows input a day with its cached share, and output a day. Cached input is part of input (Anthropic cache reads and writes are added to its `input_tokens`), and reasoning is part of output. Failed requests, turns with no output, Codex prewarm turns and traces too large to import aren't counted. On an upgraded hub, `--speed-backfill` adds every stored trace (bodies are kept forever), so recording starts with the oldest one. HTTP traces stored before `turn_speeds` existed have no finish time, so they're saved with token counts only and stay out of the speed figures. It also rewrites turns recorded before input counts were added. `GET /api/stats` and the event feed return the figures as `token_burn`: `first_at` (Unix seconds, `null` with nothing recorded) and, per window, `per_day`, `tokens`, `turns`, `covered_seconds`, `since_setup`, a relayable `message`, and `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_tokens` with a `_per_day` rate for each. They're cached for two minutes. When ClickHouse is unreachable, `token_burn` is `null` and the card says so.

## Stand-in replies

OpenAI answers some ChatGPT accounts' Astra and Sol requests with a weaker model, for hours or weeks at a time, while the reply still names the model that was asked for. The pool's own traces show it on every account at some point since 2026-11-17, and [other Codex users report the same](https://github.com/openai/codex/issues/69123). It follows the account, not the request: at the same moment, one account gets the real model and another doesn't. OpenAI hasn't explained it.

The reply's headers give it away. A genuine Astra or Sol reply carries `X-Codex-Safety-Buffering-Enabled: true`, and a stand-in's reply doesn't. (`top_p` in the reply agrees: 1.0 for the real models, 0.98 for the stand-in.) Luna and Terra never carry the header, so they aren't checked.

The headers arrive before any output, so the proxy cancels a stand-in's reply before the client sees it and sends the request to another account. It then passes that account over for Astra and Sol for three hours. The first ordinary request after that tries it again, so the hub sends no probe traffic. The account keeps serving Luna, Terra and images. When no other account can take the request, the stand-in's reply is used, because a weaker answer beats a failed turn.

`GET /v8/management/credentials` lists `stand_in` (`since`, `last_seen`, `until`, `model`) on an affected account, and the dashboard and event feed report it as a `stand_in` issue. The proxy keeps this in memory, so after a restart it is learned again from the next request. The code is in `proxy/stand-in-accounts.patch`.

If OpenAI drops the header, every account would look like a stand-in. Requests would still be answered, at the cost of one extra try per account every three hours. Remove the patch then.

## Event feed

`GET /api/events?since=<unix seconds>&limit=<1-500>` returns:
- `open_issues`: what is wrong right now, worst first.
- `events`: request errors, speed fallbacks and sign-in changes recorded after `since`, newest first.
- `request_fidelity`: the share of requests that didn't run as asked in the last 7 and 30 days; see [Served as requested](#served-as-requested).
- `speeds`: tokens per second by model and requested speed, over 24 hours and 7 days; see [Speed by model](#speed-by-model).
- `token_burn`: average tokens a day (input plus output) over the last hour, 24 hours, 7 days and 30 days; see [Token burn](#token-burn).

Every item has a `message` sentence written to be relayed as is, for example: "Ultrafast request for gpt-6.1-sol ran as Fast on IB-AI because FD_MF couldn't take it. It still succeeded (Codex CLI on Mem’s Mac Studio)." Each event also has:
- `kind`: `request_error`, `speed_fallback`, `sign_in_required`, `sign_in_restored` or `failed`
- `severity`
- a stable `id`
- a dashboard `url` for traces

To poll, pass the returned `cursor` back as `since` and skip ids you've already seen. Trace events are keyed by ingestion time, so a long request that finishes late is still delivered. The feed covers at most the last seven days.

The feed accepts the same Tailscale identity as the dashboard, or `Authorization: Bearer <key>` when `events_key_file` points to a private key file. Use the bearer form for a bot or MCP server running on a tagged device. The key grants only this read-only endpoint.

## Alerts for bots

The hub turns the event feed into alerts once a minute. Each one is told once when it starts, then once a day until someone acknowledges it:
- **Errors:** identical errors (same provider, account, model and status) collapse into one alert with a count. The alert quotes the provider's own error message when the response carried one; the event has it as `reason`.
- **Claude version refusals:** Anthropic refuses some models to Claude Code builds older than a minimum version. Those are `client_version_rejected` alerts, one per model and client, with `presented_version` and `required_version`. The message says who has to act. If the client really is too old, it says to update Claude Code there. If the client is new enough, the hub's proxy replaced its version: CLIProxyAPI passes through only the Claude Code entrypoints it recognizes and presents every other client as its built-in baseline. Then the fix is on the hub: add the app's entrypoint to `claude-header-defaults.native-entrypoints` in the proxy configuration, or upgrade CLIProxyAPI to a release with a newer baseline. The hub lists `t3-code`, the entrypoint T3 Code sends.
- **Fallbacks:** Ultrafast-to-Fast fallbacks share a single alert.
- **Standing issues:** sign-in required, account unavailable and outages alert only after they've lasted 10 minutes, or 2 minutes for outages. An issue that clears within that grace period, before anyone is told, is dropped. One that outlasted it but was never told, because no bot claimed while it stood, gets one "resolved" notice, as does one that clears after it was told but before it was acknowledged.
- **After acknowledgement:** a problem that happens again is reported again, at most once a day.

Endpoints:
- `POST /api/alerts/claim` returns what is due now and marks it told.
- `POST /api/alerts/ack` takes `{"ids": [...]}` or `{"all": true}`.
- `GET /api/alerts` lists unacknowledged alerts without side effects.

These endpoints accept the dashboard's Tailscale identity or the `events_key_file` bearer key.

`poolpilot_mcp.py` exposes these endpoints as a standard-library stdio MCP server with four tools: `poolpilot_check_alerts`, `poolpilot_acknowledge`, `poolpilot_list_alerts` and `poolpilot_status`. Configure it with `POOLPILOT_URL`, plus `POOLPILOT_KEY_FILE` when not relying on the Tailscale identity. The bot should call `poolpilot_check_alerts` every few minutes and relay exactly what it returns. Some bots run MCP servers on their own cloud machines and can't reach the tailnet. For those, `poolpilot_mcp.py --http PORT` serves Streamable HTTP on loopback, and you publish that port with Tailscale Funnel. Every request must present the secret from `POOLPILOT_MCP_TOKEN_FILE`, either as `/mcp/<secret>` or as a bearer token; anything else gets a 404. The secret only grants the four alert tools.

The MCP server logs one JSON line to stderr per request (`request`: HTTP status, duration, client address, whether it came through Funnel, user agent), per tool call (`tool`: outcome, duration, and the alert ids a claim handed off) and per hub call (`hub`: method, path, HTTP status, duration, and the underlying error such as `ConnectionRefusedError: [Errno 61] Connection refused`). Requests with a wrong secret are logged at most once a minute, with a count; the secret is never logged. Tool errors returned to the bot carry the same detail: the HTTP status or underlying error and how long the call took. When a bot reports only `fetch failed`, its request never got an answer from this server: if the log has no `request` line at that time, the request never arrived. The hub logs every `/api/alerts` call to its stderr as an `alerts_api` line with caller, status, duration and the alert ids a claim handed off.

`bot/poolpilot_notice.py` keeps a bot's own "PoolPilot is unreachable" notice once a day. That notice can't live behind the connector it reports on. A send is pending until SendToUser answers and counts only once it succeeded; a send whose result was never recorded is looked up rather than repeated. Each check is appended verbatim to `checks.jsonl`.

## Routing

Session affinity binds a provider, session identity, and model to an account. The deployed hub uses a sliding one-hour TTL. Healthy bindings retain their account, except reserve accounts don't hold onto ordinary session affinity once regular seats recover. The default `any` rebind policy can select another account after a credential-attributed failure. Actual upstream WebSocket continuations are also credential-pinned. A model change, expired binding, failed account, or client that omits a stable session ID can produce a different selection.

### Claude drain order

Claude accounts aren't shared evenly. Quota an account still has when its week resets is lost, so new conversations go to the account whose weekly limit resets soonest. Each inventory pass, `drain.py` sets every Claude credential's proxy priority from its quota. The account first in line gets 100, the next 99, and so on. The proxy keeps a running conversation on its bound account, so a new order moves only new conversations, and prompt caches stay where they are.

An account whose five-hour session is 90% used steps back until that session resets, so it leaves the queue before a request fails at the limit. An account with its week used up steps back the same way. A reserve account joins the queue in the last 48 hours before its weekly reset. Otherwise it takes work only when every regular account is out. A Claude reserve never uses the last 75% of its week. Once it has used 22% (three points short of 25%, because usage arrives in whole percents, replies already under way still finish, and Main has climbed about 3% in two busy minutes), or when its usage can't be read, the hub holds it out of rotation until its week resets. That holds even when it leaves Claude with no account, in which case requests wait for one to come back. Every Claude reply reports the account's weekly usage, so a reserve reaching its limit is held out as soon as that reply's trace is read from the spool, not at its next usage read. The account first in line and any reserve that can still take work have their quota read every two minutes, the others every five.

The reserve setting is saved in `reserve-accounts.json` in the dashboard state directory, because Claude priorities change on every pass. On first start, an account with a negative priority becomes a reserve account. Codex accounts keep priority 0, or −100 in reserve, and share requests round-robin. The web inspector shows each Claude account's place in line under **Drain order**.

#### Draw chosen accounts down first

A banked reset that is about to expire is worth most when its account is nearly empty. To spend an account's quota before you use its reset, write `draw-first.json` in the dashboard state directory:

```json
{"accounts": ["FourBoxes", "FD-Channel"], "until": "2026-12-25T07:59:00+00:00"}
```

`accounts` holds the labels the dashboard shows, Claude accounts only. The hub reads the file on every inventory pass, so a change applies within about 15 seconds and needs no restart. While at least one chosen account can serve, the chosen accounts share priority 100 and every other Claude account gets a negative priority. The proxy releases a conversation bound to a negative-priority account as soon as a chosen one is ready, so running conversations move as well, at the cost of one prompt-cache rebuild each. If the chosen accounts reach their 5-hour or weekly limits, the normal drain order applies until one of them is back. The normal order also returns at `until`, or when you delete the file.

This only steers traffic. It never uses the reset; do that yourself before it expires (see [Use a banked reset](#use-a-banked-reset)).

### When Claude runs dry

An account past its 5-hour or weekly limit doesn't always stop. If extra usage is on for its plan, Anthropic keeps answering and bills each request. The proxy can't see that, and it keeps a running conversation on the account it started on. In November 2026 that quietly spent ai's whole $500 extra-usage limit and data's $100 while other accounts still had room.

The hub now treats extra usage as the very last resort. Each usage read includes the account's extra-usage spend for the month. An account that would be billed is switched off in the proxy (`held-out-accounts.json` in the state directory) while any other Claude account can still answer, including a reserve account. It's also switched off once its spend reaches its cap. `claude_paid_caps` in `dashboard.json` maps an account's label or email to dollars a month, for example `{"ai": 100, "data": 100}`. An account without a cap is never billed. A trace whose reply was billed starts a pass at once, so an account isn't billed until its next usage read. The web inspector shows the reason under **Drain order**.

When no account can answer, the proxy holds requests until the first account is back, up to 5 hours, instead of failing them. That's `routing.retry` in the proxy config (`request-retry: 1`, `max-retry-interval: 18000`). The `provider_down` alert says which account is back first, and when. The hub never spends a banked reset by itself.

## Verification

```sh
/opt/homebrew/bin/python3 -m unittest discover
for script in test_browser_*.cjs; do node "$script" web/app.js; done
./scheduler/build.sh
python3 scheduler/test_scheduler.py
```

The suite is small on purpose. It keeps the safety checks (an account that would bill is held out, the reserve keeps 75% of its week, a reset is never spent twice or by mistake, secrets and names stay out of traces and replies, the usage key opens nothing else) and, beyond those, only the behavior tests that catch the most planted bugs under mutation testing. Before adding a test, check that it catches a bug no existing test catches. `menu/test_menu_status.py` needs PyObjC, so run it with the app's bundled packages on `PYTHONPATH`. Live provider consent still requires signing in to the intended account.

Full traces up to 32 MiB are ingested into ClickHouse. The dashboard reads a narrow `trace_metadata` table filled by a materialized view, so its queries never load trace bodies. Create both once as a ClickHouse admin with `clickhouse/trace_metadata.sql`, then backfill existing rows. On a small server, mount `clickhouse/server-limits.xml` into `config.d`. It caps ClickHouse at 1.5 GiB, so run the container with `--memory 2g`, and turns off ClickHouse's own diagnostics tables, whose merges otherwise run out of memory and starve trace ingestion. The hub used to cap it at 768 MiB. With about 20 GB of traces stored, ClickHouse sat at that cap even when idle, background merges failed, and once the traces table reached 3,000 parts every insert was refused (`TOO_MANY_PARTS`). The dashboard logs that as `Trace ingestion failed: HTTPError`. Full trace bodies and the narrow metadata are both kept forever, so the disk only grows. Bodies are stored as deduplicated chunks (`trace_chunks.py`): coding agents resend the whole conversation every turn and the proxy logs each request again per upstream attempt, so most of a trace repeats earlier ones. Text is cut at line and JSON boundaries chosen by content, and long base64 runs such as images are cut on their own, so the same content makes the same chunks wherever it appears. Each distinct chunk is stored once, numbered in arrival order so chunks from one session compress together, and the trace keeps the list. PNG and JPEG images are re-encoded as AVIF at quality 80 with macOS `sips`, and their media type is changed to match: they look the same but aren't pixel-exact. Everything else reads back byte for byte. On the hub that stores traces in about a fortieth to an eightieth of their raw size. Upgrading a hub with traces in an older format: run the chunk statements in `clickhouse/trace_metadata.sql`, then `dashboard.py <config> --compact-traces` to convert them. The event feed raises `traces_unavailable` when nothing has been saved for two minutes or when a fifth of recent saves failed, and `trace_storage_low` when ClickHouse's data disk has less than 15% free. Oversized traces are reported as deferred and stay unacknowledged in the existing disk spool, subject to its retention policy. The November 4 paired FD_MF throughput check measured faster generation for requested Ultrafast on Sol and Astra even while both response tiers reported `default`. Sol and Astra are speed tiers of their existing model entries. The Ultrafast tier stays listed through cooldowns so the picker doesn't flicker, and is withdrawn while every entitled account needs sign-in.

A Codex session over a WebSocket becomes one trace when its connection closes, which can be hours after its first turn. A normal stop of the proxy closes every connection and waits up to five seconds for the traces. The next start publishes any session that is left, also after a crash. A trace that can't be written, for example because the log disk is full, never fails its request: the request goes on, and the proxy's log says what wasn't saved. The code is in `proxy/trace-files.patch`.

## Ultrafast detection

The hub detects Ultrafast per Codex account and offers it only while an enabled account can serve it. Every 30 minutes the dashboard reads each signed-in account's own upstream Codex catalog through the proxy. A model whose catalog lists an `ultrafast` service tier is entitled, and its native tier label and description are reused. Once an account's live upstream catalog has been fetched, it takes precedence over stale `"ultrafast": true` metadata or a stale plan; only while the catalog hasn't been fetched yet do `"ultrafast": true` or a plan that includes Ultrafast (currently `promax`) fall back to the hub configuration's `ultrafast_models`. Setting `"ultrafast": false` in account metadata always disables Ultrafast for that account. The account card shows which evidence applied.

Set `tier_policy_path` in the dashboard configuration to the scheduler plugin's `policy_path`. The dashboard then writes `ultrafast_auth_ids` with every entitled credential, highest priority first, and preserves the other policy keys. The legacy `ultrafast_auth_id` key is kept for older plugin builds. Without `tier_policy_path`, maintain the policy file by hand.

## Ultrafast speed check

A catalog that lists Ultrafast doesn't prove OpenAI delivers it. From November 5 to 18, 2026 every pooled account was served at Standard speed while its catalog still listed Ultrafast, with no error and the same `service_tier` label. So the hub measures. At 7:00 each morning (hub local time; `ultrafast_check_hour` changes the hour) it sends each entitled, ready Codex account one short Ultrafast request and times the reply: about 680 output tokens, sent through the proxy's account-call route so the dashboard never handles a token. A reply that averages over 100 tokens a second can only be Ultrafast, because Fast generates about 72. A slow reply is tried once more, 20 seconds later, before it counts. A failed, refused or short reply decides nothing: the last result stands and the check is retried in 30 minutes, backing off to 6 hours.

An account that fails the check gets no Ultrafast requests. It stays in `ultrafast_auth_ids`, after the accounts that pass, with an empty `ultrafast_models` entry: the scheduler skips it for every model, and Ultrafast requests go to an account that passes, or run as Fast when none does. The hub checks a failing account again every 3 hours and routes to it again as soon as a check passes. Accounts are checked one at a time. Paused, signed-out and cooling accounts are never sent a check.

The account card shows the last result. A failing account raises the `ultrafast_not_delivered` issue on the Pool page and the event feed. `POST /api/ultrafast-check` runs the check now on every entitled, ready account. Set `"ultrafast_check": false` in the hub configuration to turn the check off; results are kept in `ultrafast-checks.json` in the state directory.

## Third-party code

CLIProxyAPI is MIT licensed. Its license is in `proxy/UPSTREAM-LICENSE`. The original subpool UI renderer and Claude UI extension are vendored under `menu/vendor`, including their PolyForm Noncommercial license and notice. Preserve those files when redistributing or updating the application. Other PoolPilot code is private project code.
