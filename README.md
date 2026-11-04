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

The menu includes account quotas, Compact/Full views, account actions, Open Web UI, Settings, and Quit. The account pool is the default web page. Model and routing controls can be expanded there independently of the menu.

## Reauthenticate an account

Click an account in the menu and choose **Reauthenticate…**. PoolPilot opens provider sign-in on this Mac and receives the localhost callback. The private dashboard relays it into the targeted OAuth session on the hub. The hub validates the original account and workspace and preserves the credential ID and operator settings.

The account pool also has **Reauthenticate…**. **Open PoolPilot** uses the installed native helper. **Sign in in browser** works without the helper. Complete provider sign-in, then paste the final localhost callback URL into the dialog. The local callback page may fail to load when the helper is absent. Close the dialog to cancel. Sessions expire after about five minutes. Success requires the proxy to report both persistence and adoption under the original credential ID.

## Hub deployment and upstream

`proxy/upstream.json` pins the exact upstream commit and archive checksum. `proxy/build.sh` downloads it, verifies the archive, applies our two patches, and builds the proxy with Go 1.26 or newer. `scheduler/build.sh` builds the separate macOS tier scheduler plugin. The scheduler selects only the entitlement-verified credential for Ultrafast and rejects incompatible pinned turns.

The dashboard runs `python3 dashboard.py /absolute/private/path/dashboard.json` on loopback. Start from `config.example.json`, fill in private file paths and authorized Tailscale users, and keep the real configuration outside this checkout. Publish only the private dashboard and inference ports through Tailscale Serve. ClickHouse and the management API stay local. Existing installations can replace the application files and restart the dashboard without restarting inference.

The dashboard account metadata accepts `label`, `plan`, and `weight` per canonical credential filename. The native menu reads those values from the hub, so every client uses the same account roster and quota weights. Unknown capacity remains uncounted until configured.

## Routing

Session affinity binds a provider, session identity, and model to an account. The deployed hub uses a sliding one-hour TTL. Healthy bindings retain their account. The default `any` rebind policy can select another account after a credential-attributed failure. Actual upstream WebSocket continuations are also credential-pinned. A model change, expired binding, failed account, or client that omits a stable session ID can produce a different selection.

## Verification

```sh
python3 -m unittest test_reauth.py test_traces.py
./scheduler/build.sh
python3 scheduler/test_scheduler.py
```

Reauth tests exercise targeted sessions, owner isolation, callback validation, retries, expiry, adoption, and the real local HTTP callback receiver. Live provider consent still requires signing in to the intended account.

Full traces up to 32 MiB are ingested into ClickHouse. Oversized traces are reported as deferred and stay unacknowledged in the existing disk spool, subject to its retention policy. Ultrafast remains hidden until the provider actually returns the Ultrafast tier. Current native requests from the entitled seat return Standard for both Sol and Astra.

## Third-party code

CLIProxyAPI is MIT licensed. Its license is in `proxy/UPSTREAM-LICENSE`. The original subpool UI renderer and Claude UI extension are vendored under `menu/vendor`, including their PolyForm Noncommercial license and notice. Preserve those files when redistributing or updating the application. Other PoolPilot code is private project code.
