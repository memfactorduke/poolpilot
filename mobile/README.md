# PoolPilot for iPhone

An Expo app for watching and managing a PoolPilot hub's accounts from an iPhone: pool health and quota, each account's
windows, resets and sign-in state, the actions the web dashboard offers (pause, reserve, banked and Fable resets, sign
in again, add an account), the shared model switches, and the sign-in history. It never sends prompts; inference stays
with Codex, Claude Code and the other clients.

## Connect

The app talks to the hub's dashboard API, the same one the web UI uses, so the hub needs no changes. Install Tailscale
on the iPhone and sign in as a user in the hub's `allowed_tailscale_users`. On first launch, enter the dashboard's
address, for example `https://hub.your-tailnet.ts.net:8319`. The app stores only that address and the last status it
read; credentials stay on the hub.

Sign-in opens the provider's page inside the app and relays the localhost callback to the hub, like the Mac helper. If
a provider's single sign-on refuses to run inside an app, **Use Safari** signs in there; paste the final
`http://localhost:…` address back into the app.

## Develop

```sh
npm install
npm run mock-hub            # a stand-in hub with invented accounts on http://127.0.0.1:8719
npm run ios                 # debug build in the simulator, connected to Metro
scripts/build-sim.sh        # self-contained Release build for the simulator
npm run typecheck && npm run lint
npm run parity              # the account model agrees with web/app.js
```

The mock hub enforces the real hub's write checks and applies every action to its own state. `POST /mock/scenario`
with `{"mode": "forbidden" | "unavailable" | "proxy_down" | "slow" | "empty" | "offline" | "normal"}` reproduces
failures, and `POST /mock/reset` restores the starting accounts. `npm run parity -- status.json` checks a saved
`/api/status` reply from a real hub.

`src/lib/model.ts` is a port of the account model in `web/app.js` (states, pool weighting, issues, resets). Change both
together; `npm run parity` fails when they disagree.

## Install on a phone

With the iPhone paired to this Mac in Xcode, `npx expo run:ios --device --configuration Release` builds, signs with
your Apple developer team, and installs it. Or use EAS: `npx eas-cli build -p ios --profile preview`.
