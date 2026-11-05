# PoolPilot web UI: mockup brief

Each mockup is one self-contained HTML file (inline CSS and JS, no network, no external fonts or CDNs; system font stacks only) that renders the **whole product** with the fixture data below. It must look like a shipped, professionally designed product, not a template. The user will compare all directions side by side and choose one.

## What PoolPilot is (the UI must make this obvious within 5 seconds)

PoolPilot pools several **subscription accounts** (ChatGPT/Codex seats and Claude seats) behind **one private gateway** running on a Mac mini ("the Mini") on a Tailscale network. All of the user's devices (Codex desktop, Codex CLI, Claude Code on several Macs) send requests to the Mini. The Mini routes each request to an account that has quota left. Reserve accounts take work only when regular accounts run out. One account is the entitled **Ultrafast** seat.

Mental model to communicate: **many accounts → one hub → every device**. The current UI is a generic card grid that never explains this.

## Questions the UI answers, in priority order

1. **Is it working?** Hub online, proxy reachable, trace storage healthy.
2. **How much capacity is left, and when does more come back?** Each provider has a pool. Pool capacity is the weighted remaining quota of its *regular* (non-reserve) seats, weighted by plan (Pro = 25, Pro Lite = 5, Plus/Team = 1). Two windows matter: **Session** (5-hour rolling) and **Weekly**. Claude also has per-family weekly caps (Opus, Sonnet).
3. **Does anything need me?** Accounts that require sign-in. This is the main call to action. One click starts **Reauthenticate**.
4. **Per-account detail:** quota windows with reset times, plan and weight, Ready / Reserve / At limit / Sign-in required, Ultrafast seat, last sign-in, access-token expiry, 30-day reauth count. Actions: Reauthenticate, Move to reserve or back, view sign-in history. Pool-level action: **Add account**.
5. **Models:** one shared catalog that applies to every device. Each model has an on/off switch, provider, which ready accounts serve it, and speed (Standard / Fast / Ultrafast). Some are off by default. Footnote: clients with a cached model picker need a restart. Action: Refresh catalog.
6. **Sign-ins:** history of sign-ins, reauths, automatic token refreshes, expiry, and "Reauthentication needed" transitions. Filter by account. Metrics: reauths in 30 days, accounts needing sign-in now.
7. **Traces:** recent requests. Columns: time, model/path, account, HTTP status, requested tier → upstream tier, transport (HTTP/WebSocket). Filters: provider, tier, model. Clicking a row opens the full captured request/response payload.
8. **Sign-in flow (modal):** three steps: *Open sign-in → Sign in with provider → Ready on the hub*. Primary button "Continue in PoolPilot ↗" (opens native helper), secondary "Use browser without helper" (reveals: Open provider sign-in link + paste final localhost callback URL field + Complete sign-in). Footer shows the remaining time in a five-minute window and Cancel.

Navigation: Pool (default), Models, Sign-ins, Traces. Every page must be reachable in the mockup (client-side tab switching), and the sign-in modal must open from the Claude Pro "Reauthenticate" button. Show it at the "Sign in with provider" step with a live countdown. The add-account modal (provider select + name) is a nice-to-have.

The macOS menu-bar popover (native, SF Pro, compact, grey system popover) is already liked and stays as it is. The web UI is the full-detail companion to it.

## Fixture data (use exactly this, so mockups compare fairly)

"Now" is **Wed Nov 4 2026, 14:32** local time.

Hub: `openclaws-mac-mini` ("Mini"), online, proxy OK, ClickHouse trace storage OK, last trace import 14:32, inventory refreshed 14:31, last catalog refresh 14:30. Inference endpoint `https://openclaws-mac-mini.tailc90c8f.ts.net:8317`.

Last 24 h: **4,812 requests**, **37 errors** (0.8%), **612 Ultrafast**, **1.9 GB** captured.

Connected clients seen in the last 24 h (optional, for directions that show the device side): MacBook Pro (Codex desktop, Claude Code), Mac Studio (Codex CLI, Claude Code), Mini itself (Codex CLI).

### Codex accounts
| Label | Plan (weight) | State | Session left (resets) | Weekly left (resets) | Notes |
|---|---|---|---|---|---|
| Duke Pro | Pro (25) | Ready | 62% (15:10 today) | 71% (Sat Nov 7, 09:00) | **Ultrafast seat**. Last sign-in Oct 28. Token expires Nov 11. 1 reauth / 30 d. 9 models |
| Pro Lite | Pro Lite (5) | **At limit** (session 0%) | 0% (15:48 today) | 23% (Fri Nov 6, 22:00) | Last sign-in Oct 30. 0 reauths. 9 models |
| Team Seat | Team (1) | Ready | 18% (15:05 today) | 44% (Sun Nov 8, 11:30) | Last sign-in Oct 19. 2 reauths. 8 models |
| Plus Personal | Plus (1) | **Reserve** | 100% (n/a) | 92% (Mon Nov 9, 08:00) | Last sign-in Oct 12. 0 reauths. 8 models |

Codex pool (regular seats, weighted): **Session 51% left**, **Weekly 62% left**. Next session capacity returns at 15:05 (Team Seat).

### Claude accounts
| Label | Plan (weight) | State | Session | Weekly | Opus | Sonnet | Notes |
|---|---|---|---|---|---|---|---|
| Claude Max | Max 20× (25) | Ready | 54% (16:40) | 66% (Thu Nov 5, 18:00) | 80% | 71% | Last sign-in Nov 2. 1 reauth / 30 d. 3 models |
| Claude Pro | Pro (1) | **Sign-in required** | n/a | n/a | n/a | n/a | Needs sign-in since Nov 4, 11:07. Last sign-in Oct 21. 3 reauths / 30 d |
| Claude Spare | Pro (1) | **Reserve** | 100% | 97% (Tue Nov 10, 07:00) | n/a | n/a | Last sign-in Oct 25. 0 reauths. 3 models |

Claude pool (regular seats, weighted): **Session 54%**, **Weekly 66%**. One account needs sign-in.

### Models (16 total, 10 enabled)
Codex, in capability order:
- GPT 6 Astra `gpt-6-astra`: on, Ultrafast (served by Duke Pro, Pro Lite, Team Seat)
- GPT 6.1 Sol `gpt-6.1-sol`: on, Ultrafast
- GPT 6.1 Terra `gpt-6.1-terra`: on, Fast
- GPT 6 Luna `gpt-6-luna`: on, Fast
- GPT 6 Sol `gpt-6-sol`: **off**
- GPT 5.6 Sol `gpt-5.6-sol`, GPT 5.6 Terra `gpt-5.6-terra`, GPT 5.6 Luna `gpt-5.6-luna`: **off**
- GPT Image 2 `gpt-image-2`: on, Standard
- Codex Auto Review `codex-auto-review`: on, Standard (internal review model)

Claude:
- Claude Opus 5.5 `claude-opus-5-5`: on, Standard (served by Claude Max)
- Claude Sonnet 5.5 `claude-sonnet-5-5`: on, Fast
- Claude Haiku 5.5 `claude-haiku-5-5`: on, Standard
- Claude Fable 5 `claude-fable-5`, Claude Fable 5.1 `claude-fable-5-1`: **off**
- Claude Opus 5 `claude-opus-5`: **off**

### Sign-in history (newest first)
- Nov 4 11:07 · Claude Pro · **Reauthentication needed** · Proxy
- Nov 4 09:58 · Duke Pro · Token refresh reported · Proxy
- Nov 3 22:14 · Team Seat · Access token expired → renewed automatically 22:15 · Proxy
- Nov 2 16:20 · Claude Max · **Reauthenticated** · Mac app
- Nov 2 16:19 · Claude Max · Provider sign-in received · Mac app
- Nov 2 16:18 · Claude Max · Reauthentication started · Web UI
- Oct 30 10:02 · Pro Lite · Account added · Web UI
- Oct 28 08:41 · Duke Pro · Reauthenticated · Mac menu
- Oct 27 19:30 · Team Seat · Sign-in window expired · Web UI
- Oct 21 13:12 · Claude Pro · Reauthenticated · Web UI

Reauths in 30 days: **7**. Need sign-in now: **1**. Tracking began Sep 30 2026.

### Traces (newest first; 14:32 down to 14:27)
| Time | Model / path | Account | Status | Requested → upstream | Transport |
|---|---|---|---|---|---|
| 14:32:08 | gpt-6.1-sol · /v1/responses | Duke Pro | 200 | ultrafast → default | WebSocket |
| 14:31:55 | claude-sonnet-5-5 · /v1/messages | Claude Max | 200 | auto → default | HTTP |
| 14:31:40 | gpt-6-astra · /v1/responses | Duke Pro | 200 | priority → priority | WebSocket |
| 14:31:12 | gpt-6.1-terra · /v1/responses | Team Seat | 200 | default → default | HTTP |
| 14:30:58 | claude-opus-5-5 · /v1/messages | Claude Max | 529 | auto → default | HTTP |
| 14:30:31 | gpt-6-luna · /v1/responses | Pro Lite | 429 | default → n/a | HTTP |
| 14:30:30 | gpt-6-luna · /v1/responses | Team Seat | 200 | default → default | HTTP |
| 14:29:47 | /v1/models | n/a | 200 | n/a | HTTP |
| 14:28:02 | gpt-6.1-sol · /v1/responses | Duke Pro | 200 | ultrafast → default | WebSocket |
| 14:27:19 | claude-haiku-5-5 · /v1/messages | Claude Max | 200 | auto → default | HTTP |

Trace detail sample: a short JSON request (`model`, `input`, `service_tier`, `stream: true`) followed by response headers and a few SSE `event:` lines. Keep it believable and short.

## Quality bar

- Feel like a real product from a top design team: considered type scale, spacing rhythm, alignment, restraint. No lorem ipsum, no emoji icons. Draw icons inline as SVG.
- Visual hierarchy follows the priority list above. The pool page must answer "is it working / how much is left / does anything need me" before anything else.
- Numbers: tabular figures. Percent *left*, not used. Show reset times as relative plus absolute ("in 33 min · 15:05").
- States must be visually distinct: Ready, Reserve, At limit, Sign-in required, Off.
- Desktop first (1440×900 is the review size). It must not break at 1024 wide. Mobile is out of scope for the mockup.
- Light and dark: build the mode the direction calls for. Add the other mode only if it comes cheap.
- Motion: subtle and purposeful (bar fills, tab changes, modal entrance), with `prefers-reduced-motion` respected.
- Accessible: real buttons, visible focus rings, sufficient contrast, `role="switch"` on toggles.
- Banner at the very top or a corner tag: "Direction N · Name" so the user can tell files apart. Keep it small and unobtrusive.
- Verify your work by screenshotting with headless Chrome, e.g.
  `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --disable-gpu --hide-scrollbars --window-size=1440,1000 --screenshot=/tmp/out.png file:///ABS/PATH.html`
  To screenshot other tabs or the modal, support a URL hash, e.g. `#models`, `#signins`, `#traces`, `#signin-modal`, so each state loads directly. Read the screenshots, fix what looks off, and repeat until it is genuinely excellent.
