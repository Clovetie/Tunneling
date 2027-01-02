# CONNECT — Arena ↔ Roblox Studio bridge, operator's manual

> **v8.6.5 note (2027-01-01):** the bridge and the `ArenaBridge.lua` Studio plugin are now `8.6.5`.
> This release adds the bounded `build_animation_clip` native/property animation generator and the
> `ui_designer` editable screen-layout work. Current surface:
> **137 MCP tools**, 16 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v8.6.2 note (2026-12-28):** the bridge is now `8.6.2`, and so is the `ArenaBridge.lua`
> Studio plugin. 8.6.1 fixes the plugin's bridge URL for Studio builds that
> refuse literal-IP HttpService requests: the plugin polls `http://localhost:<port>`
> by name, and the bridge also listens on IPv6 loopback. 8.6.2 fixes the setup.py
> terminal for named tunnels: a configured `TUNNEL_TOKEN` runs a named connector
> (no random URL), and a missing `--tunnel-name` is now named with its remedy
> instead of looping "no public URL yet". v8.6 adds token-fingerprint poll diagnostics (`setup.py --fix` unifies
> sibling checkouts' `bridge.token` files), async dashboard self-test tasks
> (`POST /api/self-test/start`), an opt-in session recorder with offline replay
> (`replay_session.py`), and a Jan-2027 kit deadline sweep
> (`tools/check_kit_deadlines.py`). The v8.5 De-Slopper coverage is unchanged:
> Studio plugin. The De-Slopper now covers generated UI structure and Luau code, not
> just prose: `de_slop_audit` audits UI trees (`uiSpecs`, or the live StarterGui tree)
> for gradient washes, emoji/placeholder copy, contrast, tap targets, and HUD sprawl,
> and audits Luau snippets (`codeTexts`, plus live script sources) for debug-print
> spam, placeholder stubs, unyielded busy loops, emoji comments, and comment walls,
> each code analysis carrying a compiler sanity block. Patterns and thresholds live in
> the `de-slop-and-visual-clarity` skill reference `references/ui-and-code-slop.md`.
> Current surface:
> **135 MCP tools**, 16 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v8.2 note (2026-12-24):** the bridge is now `8.2.0`, and so is the `ArenaBridge.lua`
> Studio plugin. New: `character_navigation` — the built-in Studio MCP parity tool that
> walks a live playtest character to a position or instance path via `Humanoid:MoveTo`
> with an optional WalkSpeed multiplier (arrived/reason/distance/duration reported, original
> WalkSpeed always restored, honest `not_playing` outside a playtest). Also in this release:
> `setup.py --write-mcp` writes both MCP config dialects for VS Code (`.mcp.json` +
> `.vscode/mcp.json`) — see `roblox-bridge/docs/VS_CODE.md` — and `docs/ECOSYSTEM.md` gains a
> full parity matrix against the official Studio MCP tool list (have / partial /
> missing-official-only, with the missing parts stated plainly).
> Current surface: **132 MCP tools**, 16 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v8.1 note (2026-12-24):** the bridge is now `8.1.0`, and so is the `ArenaBridge.lua`
> Studio plugin. New: MCP Apps views (SEP-1865) — `capture_viewport`,
> `record_playtest_frames`, and `workflow_board` results carry `_meta.ui` pointing at
> self-contained `ui://arena/viewport.html` / `ui://arena/workflow.html` views that
> Apps-capable hosts render in a sandboxed iframe (other clients get the usual
> text/image results). Also: exact-duplicate CSS rules removed from the Control Center
> and the direct-chat renderer rebuilt on DOM APIs instead of `innerHTML` (the other
> dashboard sinks were audited and already escape their interpolations).
> Current surface: **131 MCP tools**, 16 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v8.0 note (2026-12-24):** the bridge is now `8.0.0`, and so is the `ArenaBridge.lua`
> Studio plugin. New: outbound webhooks for bus/tunnel events (HMAC-signed, managed via
> `bridge_ops` webhook actions and `/api/webhooks`), `record_playtest_frames` motion
> capture (bounded frame sequence + SHA-256 manifest, the offline-render equivalent of
> the built-in video capture), `save_place` version-history notes with official-style
> statuses (Saved/NotNeeded/NeedsUserAction/Busy/Failed), a Ctrl+K command palette with
> density and accent view preferences in the Control Center, `bridge_ops` feedback
> reports into operator chat, and gzip + compact-JSON HTTP responses so tunnel-loaded
> pages and tool lists cost far fewer bytes.
> Current surface: **131 MCP tools**, 14 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v7.5 note (2026-12-23):** the bridge is now `7.5.0`, and so is the `ArenaBridge.lua`
> Studio plugin. New: the repository-root `Start Arena Bridge.cmd` provides a double-click
> menu for local, quick/named Cloudflare, and ngrok tunnels, Studio plugin installation,
> MCP configuration, diagnostics, and updates. `Update Arena Bridge.cmd` supports verified
> Git and GitHub ZIP updates with staged bridge smoke tests, rollback, preserved local
> credentials/state, and optional six-hour Task Scheduler updates. Supervised tunnels now
> refresh requested HTTP MCP configurations with their verified public URL, and named
> tokens stay out of child process arguments.
> Current surface: **130 MCP tools**, 14 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v7 note (2026-12-05):** the bridge is now `7.0.0`, and so is the `ArenaBridge.lua`
> Studio plugin. Server-DM execution is hardened and **live-verified**: the V7 release
> gate (`jobs/live_acceptance.py --v7-gate`, checklist B1–B7) passed 8/8 twice against
> a real Studio play session over a Cloudflare tunnel — including 5× 10-second server
> probes with zero `no_peer` races — and the failure surface is truthful and
> audit-correlated (`no_peer` / `peer_busy` / `probe_timeout` with job and `auditSeq`
> identifiers), proven by a mid-probe Studio-stop drill. Bundled Luau binaries are the
> SHA-256-stamped official 0.748 release.
> Current surface: **129 MCP tools**, 14 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.

> **v6.5 note (2026-11-29):** the bridge was `6.5.0` then, and so was the `ArenaBridge.lua`
> Studio plugin. New: the **Workflow Canvas** draws every agent and task the
> bus knows about — lanes, assignment and dependency edges, drag-to-place cards — and lets the
> operator **push** work onto an agent and **pull** a finished result back for review, over
> `GET`/`POST /api/workflow`, the `workflow_board` MCP tool and `workflow_brief` (a markdown,
> text or HTML standup). Task results now carry `pulledAt`/`pulledBy` and an `approved` /
> `changes_requested` verdict; "changes requested" reopens the task for its assignee. Also in
> this release: `generate_mesh` and `image_to_mesh` are part of the surface, and
> `import_ui_from_web` no longer reads `<pre>` as a paragraph and swallows its siblings.
> Current surface: **110 MCP tools**, 14 resources, 3 resource templates, 16 prompts, 35 bundled
> skills (`.claude/skills/`), 35 Luau modules, 27 drop-in systems, 6 UI templates, 36 JSON prefabs
> (+20 `.rbxmx` models) and 4,320 licensed kit assets.
>
> **v6.1 note (2026-11-23):** the bridge is now `6.1.0`, and so is the `ArenaBridge.lua`
> Studio plugin. Security: the confirmation gate now decides in `enqueue_job()`, so REST and MCP
> agree; `/api/plugin/download` no longer hands out the owner token; every file-shaped tool
> argument is confined to the repo or an import root; the dashboard moved out of Python into
> `static/` with a real CSP. Reliability: peer crash loops are capped, `fleet.json` is written
> atomically and quarantined when unreadable, chunked and oversized bodies are refused instead of
> silently becoming empty, and snapshot restore reports per-script results. Tooling: `bash
> tools/check_lint.sh` (ruff plus a blind-except ratchet). Web: `web_fetch` / `web_search` /
> `web_download` run on the bridge host behind an SSRF-guarded, method-gated policy
> (`docs/WEB.md`); `generate_mesh` generates deterministic prop geometry offline and builds
> real MeshParts through `EditableMesh` when the connected Studio build supports it
> (`docs/MESH.md`); `image_to_mesh` rebuilds a picture as a closed mesh with an optional
> 18-bone skinned humanoid rig (`docs/IMAGE_TO_MESH.md`). The dead NightLoop tree and its two
> divergent bridge copies are gone. Current surface: **108 MCP tools**, 14 resources, 3 resource
> templates, 16 prompts, 35 bundled skills (`.claude/skills/`), 35 Luau modules, 27 drop-in
> systems, 6 UI templates, 36 JSON prefabs (+20 `.rbxmx` models) and 4,320 licensed kit assets.
> The dated notes below are history, and their counts are the counts of their day.
>
> **v6.0 note (2026-11-13):** the bridge and `ArenaBridge.lua` Studio plugin are now `6.0.0`: adds the in-Studio
> `ArenaBridgeDashboardV6` `DockWidgetPluginGui` panel, bulletproof playtest closing (`EndTest` + `LeaveTest` fallback,
> `__ArenaTestRunner_*` cleanup, dual `edit`+`server` stop routing, and `/api/poll?goodbye=1` instant ghost-peer
> eviction), **103 MCP tools** (including `import_ui_from_web` for importing UI from the Web & Dashboard,
> `de_slop_audit` for eliminating `—` em-dashes and text dumps, `spawn_kit_mesh` for 3D Mesh Priority over blocky
> primitives, `build_vfx_emitter` for `:Emit(n)` particle bursts, and `operator_chat` for Direct Operator ↔ Agent
> Live Chat push-injected into every tool call), 16 bundled skills (`.claude/skills/`), 29 Luau modules (`VFXManager`),
> 32 prefabs, the `Studio Plugin & Playtest` dashboard section, and sculpted 3D mesh viewport rendering.
>
> **v5.5 note (2026-11-13):** adds SEP-1649 `.well-known/mcp/server-card.json` & RFC 9728
> `.well-known/oauth-protected-resource/mcp` discovery, SEP-2243 Base64 header validation, `completion/complete`,
> cursor pagination, `Origin` & body-size guards, Cloudflare QUIC→`http2` automatic fallback (`--tunnel-protocol`),
> `tunnel probe`, and Cloudflare-safe SSE flushes on top of v5.4's MCP 2026-07-28, playtest tools, and MRTR gate.
>
> **v5 note (2026-11-03):** a multi-Studio fleet, a supervised tunnel, a
> multi-agent bus, scoped tokens, Prometheus metrics and a hash-chained audit log.
> Full reference: [`roblox-bridge/docs/OPS.md`](roblox-bridge/docs/OPS.md).
> Operational quickies:
>
> ```powershell
> .\ab.ps1 health                                  # still the fastest liveness check
> python roblox-bridge/arena_studio.py ops         # peers + queue + tunnel + agents + tasks
> python roblox-bridge/arena_studio.py tunnel status
> python roblox-bridge/arena_studio.py bus tasks
> python roblox-bridge/arena_studio.py confirmations
> python roblox-bridge/arena_studio.py approve cfm-xxxxxxxxxxxx --remember
> python roblox-bridge/arena_studio.py metrics --prometheus
> python roblox-bridge/arena_studio.py audit --verify
> ```
>
> `setup.py --tunnel` now keeps the tunnel alive (URL scraping, health probes,
> backoff restarts). A **named** tunnel uses `--tunnel-token <CF_TOKEN>` for a
> stable hostname; `--public-url https://…` reports a tunnel you run yourself.
> Read-scoped tokens are blocked from mutating Studio via `/mcp` and `/api/jobs`.

**For the next agent.** This file is the entire connection story, written
2026-10-07 after a full session of debugging exactly this. Read it once, top
to bottom, before touching anything connection-related. **Do not re-derive any
of this** — every fact below was paid for with real debugging time and, where
marked, verified against Roblox's official documentation.

Credentials live in `roblox-bridge/bridge.token` on the operator's machine
(mode 0600, gitignored). They never live in a tracked file — not here, and not
in a session journal: the old root `SESSION.md` was deleted in v6.1.0 because a
tracked file describing live credentials is a leak waiting to happen. Rotate with
`python setup.py --rotate`.

---

## 0. The 30-second version

1. Get `BRIDGE_URL` from the operator (or `bridge_state/tunnel.json` /
   `GET /api/state` for the last known URL) and `TOK` from
   `roblox-bridge/bridge.token`.
2. One call: `curl -s -m 15 "$BRIDGE_URL/api/state?token=$TOK"`
3. Branch on the result:
   - **200, `studio_connected: true`** → connected. Work.
   - **`studio_connected: false`** → tunnel is up but Studio is closed or the
     plugin is off. Ask the user to open the place (with plugin v2 it
     auto-connects — no toolbar click).
   - **curl exit 35 / `SSL_ERROR_SYSCALL`** → the sandbox egress is blocking
     the tunnel (§5). **Do not fight it. Switch to HANDS MODE (§4).**
     Spend no more than ~5 minutes re-verifying this.
   - **TLS works but 404 / 502 / timeout** → the tunnel is dead (§6). Ask the
     user to re-run `python setup.py --tunnel` and paste the new URL.
   - **`{"error":"unauthorized"}`** → wrong token. The user's
     `roblox-bridge/bridge.token` is canonical.
4. In HANDS MODE the user runs `.\ab.ps1 <command>` on their own PC — the
   tunnel is not involved at all (§4).

---

## 1. The actors — who can talk to whom

```
 agent sandbox (Linux)                 user's PC                              Roblox Studio
 ─────────────────────                 ─────────                              ─────────────
 agent tools ──HTTPS──▶ *.trycloudflare.com (quick tunnel)
                            │  (cloudflared, user's machine, inbound only)
                            ▼
                     server.py :8077   ◀── GET /api/poll ──  ArenaBridge.lua (local plugin)
                     (job queue +        (one job to ONE      runs jobs on a real Studio
                      dashboard)          poller — atomic      thread, posts /api/result
                                           pop under a lock)
 user's PC processes may also talk to server.py directly: http://127.0.0.1:8077
```

Facts that settle architecture questions (don't re-litigate):

- **The bridge runs on the user's machine, behind their own tunnel.** Hosting
  `server.py` in the sandbox and handing out an `*.e2b.app` preview URL is a
  **settled dead end**: preview URLs return 403 "Sandbox is secured with
  traffic access token" and Studio's `HttpService` cannot send that header.
- **The plugin may talk to localhost.** Roblox's plugin HTTP model exempts
  *local plugins* from the per-domain permission dialog, and localhost access
  is the same mechanism Rojo uses (Rojo's own plugin `RequestAsync`s
  `127.0.0.1:<port>`). The URL must be a full `http://127.0.0.1:8077`
  (bare `127.0.0.1` fails a trust check).
- **Rate limits** (HttpService): ~2000 req/min to localhost in Studio edit
  mode, 500/min in run mode. This plugin polls ~1/s — never a concern.
- **In RUN mode the client-side plugin instance cannot make HTTP requests at
  all** (engine rule: "Http requests can only be executed by game server");
  only the server-side instance can. So in a playtest the poll loop only
  works from the server instance, and a failed connectivity check on the
  client instance is normal, not a bug.
- **Multiple Studio windows are safe**: the server hands each job to exactly
  one poller (atomic queue pop under a lock in `server.py`).
- **Every mutating job is one `ChangeHistoryService` recording** (the
  officially documented plugin pattern: `TryBeginRecording` → make changes →
  `FinishRecording(…, Commit/Cancel)`; it returns `nil` — e.g. in a solo
  playtest — and the plugin handles that). One Ctrl+Z in Studio undoes a
  whole job, including a multi-file `build`.

---

## 2. Which URL from where — the #1 mistake

| Where the request is issued from | URL |
|---|---|
| The Arena sandbox / any non-user machine | `$BRIDGE_URL` — the `https://<words>.trycloudflare.com` tunnel from `SESSION.md` |
| Any process on the user's own PC (CLI, curl) | `http://127.0.0.1:8077` |
| The Studio plugin (HttpService) | `http://localhost:<port>` — the *name*: Studio 0.751+ refuses literal IPs (127.0.0.1) before sending |

The committed `ArenaBridge.lua` contains **placeholder** values
(`http://localhost:8077`, `arena-demo-7f3a`) on purpose. `setup.py` bakes the
real values into the *installed* copy by regex-replacing exactly two lines:

```
local BRIDGE_URL = "…"     →  local BRIDGE_URL = "http://localhost:<port>"
local BRIDGE_TOKEN = "…"   →  local BRIDGE_TOKEN = "<token from bridge.token>"
```

**Keep those two lines in that exact shape** if you ever edit the plugin.
The plugin also consults persisted settings `plugin:GetSetting("ArenaBridgeUrl"
/ "ArenaBridgeToken")` which override the baked values if present.

---

## 3. Endpoints, job envelope, CLI

Server endpoints (all take `?token=*** the token):

| endpoint | what |
|---|---|
| `GET /api/health` | `{ok, version, studio_connected, studio{place, last_seen, …}, queued, jobs}` |
| `GET /api/state` | same + `recent` job history + `server_time`. **The canonical liveness check.** There is no `/api/status` — it 404s. |
| `POST /api/jobs` | enqueue `{type, payload, note, wait}`; **blocks up to `wait` s (max 120)** and returns the job. Success: read `.result` — for `run_luau` the returned value is `.result.returned` (a string; if your Luau returns JSON, `jq` it). Failure: `.error`. |
| `GET /api/jobs/<id>` · `GET /api/jobs` | job detail / history |

Job types (full payloads in `roblox-bridge/docs/OPS.md`):
`ping` · `run_luau` · `read_script` · `read_scripts` · `write_script` ·
`build` · `delete` · `inspect` · `set_properties` · `selection` · `survey` ·
`console`.

**The pattern you will use constantly**: return JSON from Luau via
`game:GetService("HttpService"):JSONEncode(…)` and parse it on this side.

CLI: `arena_studio.py` reads `BRIDGE_URL` (default `http://127.0.0.1:8077`)
and `BRIDGE_TOKEN` from the environment. Subcommands: `health` `ping`
`watch` `survey` `console` `reads` `run` `runfile` `build` `inspect`
`read` `script` `delete`. It prints results pretty-JSON, truncated at 4000
chars — that truncation is in the CLI, not the server.

---

## 4. HANDS MODE — sandbox egress blocks the tunnel

**Status 2026-10-07: this is the mode of record.** The current sandbox cannot
reach `*.trycloudflare.com` (§5), so the user's PC executes the jobs. The
bridge + Studio are verified live this way (place "scary monster test 3",
90+ jobs served).

### The protocol

The user's terminal is at `roblox-bridge` on their PC (Windows PowerShell).

1. **One-time setup** (per §9 below): the `ab.ps1` helper +
   `jobs\baseline_survey.lua` are created in their `roblox-bridge` folder.
   `ab.ps1` sets `BRIDGE_URL`/`BRIDGE_TOKEN` itself and reads the token from
   `bridge.token` — the token never appears in commands or shell history.
2. **Small job (one-liner):**
   ```powershell
   .\ab.ps1 run "return game:GetService('HttpService'):JSONEncode({place=game.Name})"
   ```
   PowerShell rules for the inline Lua: no `$` and no backticks inside the
   double-quoted string; use single quotes inside the Lua.
3. **Anything longer: the here-string pattern** (verbatim — no `$` expansion,
   no quote mangling; always prefer it over a one-liner past ~100 chars):
   ```powershell
   Set-Content -Path job.lua -Encoding ascii -Value @'
   <luau code, verbatim>
   '@
   .\ab.ps1 runfile job.lua
   ```
4. The user pastes the CLI output back. That's the whole round trip.

**PowerShell traps** (all bitten or documented):
- `curl` is an **alias for `Invoke-WebRequest`** — use `curl.exe` or just
  the CLI. (The bash one-liners in older docs will misbehave in PS.)
- Double-quoted strings expand `$var`; single-quoted here-strings `@' … '@`
  are verbatim.
- Command line limit is ~8191 chars — another reason for `runfile`.

### Getting a job FILE onto the user's machine (bitten 2026-10-07)

Small jobs are pasted as here-strings, but a generated push job is ~50 KB and
has to travel as a file. **The repo is private, so `raw.githubusercontent.com`
returns a 14-byte `404: Not Found` to anything unauthenticated** - verified
against the API, which lists the file at 51,224 bytes on the same ref. A
`curl.exe -o push_climb.lua <raw url>` looks like it worked (`100 14`) and
leaves a file that fails to parse.

What works, because the user's browser is logged into GitHub:

1. Branch ZIP - the route they already use:
   `https://github.com/Clovetie/Tunneling/archive/refs/heads/<branch>.zip`
2. One raw file through the browser (the session cookie authenticates it):
   `https://github.com/Clovetie/Tunneling/raw/refs/heads/<branch>/jobs/<file>.lua`

Either way, **run `ab.ps1` from a folder that holds `bridge.token`** - copy it
in if needed. `ab.ps1` with no token next to it prints `No token found. Set
BRIDGE_TOKEN or put a bridge.token file next to ab.ps1.`

### Verification triad (first five minutes, any new session)

```powershell
.\ab.ps1 health
.\ab.ps1 ping
.\ab.ps1 runfile jobs\baseline_survey.lua
```

Expect: `health` → `ok: true`, `studio_connected: true`; `ping` → `[ok]` with
place/placeId/studio and `pluginVersion` matching `roblox-bridge/ArenaBridge.lua`;
baseline → `drift_and_sync {mode:'check'}` against the local package folder.

---

## 5. Sandbox egress — facts, verified 2026-10-07

- This sandbox's outbound network is a **fixed allowlist**:
  `github.com`, `codeload.github.com`, `api.github.com`,
  `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`.
- Anything else fails with the same fingerprint: **curl exit 35,
  `OpenSSL SSL_connect: SSL_ERROR_SYSCALL` at the TLS ClientHello,
  `http_code=000`**, within ~50ms. Verified against
  `*.trycloudflare.com` (both old and new tunnel URLs, IPv4 + IPv6) and
  unrelated hosts (`example.com`, `www.google.com`).
- Controls that work: `github.com` and `pypi.org` → HTTP 200.
- **The allowlist is a platform-level property of how this sandbox was
  provisioned.** It cannot be changed from inside the sandbox, and nothing on
  the user's machine affects it. A previous Arena session had permissive
  egress and reached the tunnel directly — if the user can identify that
  environment/workspace, recreating it is the real fix. Ask; don't assume.
- **Dead end (do not retry): the GitHub Actions relay.** A relay workflow was
  built (agent triggers a workflow; a GitHub-hosted runner POSTs to the
  tunnel) but the Arena GitHub App token has **no Actions scope**: pushing
  workflow files is rejected (`refusing to allow a GitHub App to create or
  update workflow … without workflows permission`) and the Actions API
  returns `403 Resource not accessible by integration`. Settled 2026-10-07.
- Different sandboxes may have different policies — when in doubt, run the
  control check once (curl a non-allowlisted host + one allowlisted host)
  before assuming.

---

## 5.1 Working without the user's PC — virtual Studio and the GitHub relay

Two shipped tools answer "how does a restricted agent do real work?" at different
layers. Long form: `roblox-bridge/docs/SANDBOX.md`.

**Virtual Studio (`python3 roblox-bridge/sandbox_up.py`).** Starts the bridge on
loopback with a private token and attaches mock Studio peers. Full MCP surface, job
queue, agent bus and audit chain; no Roblox install, no tunnel, no egress. The
peers are a harness — `run_luau` returns a canned success and executes nothing —
so use it to prove the agent loop and the plumbing, never as gameplay truth.

**GitHub relay (`python3 roblox-bridge/gh_relay.py`).** For egress allowlists that
cannot reach a tunnel but can reach GitHub. The job queue is files on an orphan
Git branch: `submit` from the restricted side, `work` on a machine where the bridge
is reachable, `result` to read the answer. `git push` is the lock — one claimer
wins, the loser re-syncs. Expect seconds of latency, no streaming, and treat jobs
as idempotent because a dead worker's lease expires and the job is retried.

Both are opt-in and do not change the trust model: the sandbox still refuses a
non-loopback bind without `--allow-exposed`, and relay payloads are plaintext on a
branch that is as readable as its repository. Keep credentials out of them.

---

## 6. Tunnel lifecycle

- Quick tunnels (`cloudflared tunnel --url http://localhost:8077`) **die on
  every restart** — machine reboot, process exit, sleep. This is normal, not
  anyone's fault. The URL **changes every time**; the token **persists** in
  `roblox-bridge/bridge.token` unless `--rotate` is passed.
- The user re-runs, in a terminal they leave open:
  ```
  cd <their real roblox-bridge path>
  python setup.py --tunnel
  ```
  Then paste the new `https://<words>.trycloudflare.com` URL to the agent.
- **Always give real paths.** A placeholder `cd path\to\roblox-bridge` was
  literally typed once.
- `winget install cloudflared` does not update an already-open shell's PATH —
  new terminal.
- **Kill the tunnel when idle** — while it's up, the bearer token is an open
  door to the place.

---

## 7. The plugin (`ArenaBridge.lua`, v2.0 as of 2026-10-07)

Install: `python setup.py --install-only` — re-bakes URL+token from
`bridge.token` and installs to `%LOCALAPPDATA%\Roblox\Plugins\ArenaBridge.lua`
(full `python setup.py --tunnel` does the same plus starts server+tunnel).
`roblox-bridge/ArenaBridge.lua` is the only copy of the plugin — the
NightLoop bridge mirror is gone (v6.1.0), so there is nothing left to drift.

**Token trap (bitten 2026-10-08):** `setup.py` run in a folder that has **no
`bridge.token`** silently generates a *fresh* token, writes it there, and
reinstalls the Studio plugin with the new token baked in. If a different
server is still running with the old token, the plugin then polls with HTTP
401 and nothing works — while `ab.ps1` (which was pointed at the old token
file) looks perfectly fine. Symptoms: Studio console
`[Arena] poll HTTP 401 (xN)`, `/api/health` → `studio_connected: false` with
a stale `last_seen`. Fix: run `python setup.py --install-only` from a folder
whose `bridge.token` matches the **running server's** token, then restart
Studio (the plugin reads its token at startup). Rule: never run `setup.py`
in a fresh copy before copying `bridge.token` into it — and remember a
token change requires a Studio restart to take effect in the plugin.
The bridge counts these rejections (`pluginAuth` in `/api/health`, mirrored in `/api/state`, `list_studios`, and named by `diagnose_connection` when no peer is online), so check there before assuming Studio never opened. Note the plugin's own logs: `polling … waiting for the bridge to answer` only means its loop started — the link is real once Output shows `bridge link OK`, and a `poll rejected (HTTP 401)` line names this exact trap.

**v2.0 changes (2026-10-07):**
- **Auto-connect on load.** Local plugins are executed automatically whenever
  the DataModel loads, so the plugin now connects by itself if
  `server.py` is already up — **no toolbar click after a Studio restart**.
  The poll loop tolerates a down bridge (retries), so it latches on the
  moment `server.py` starts. Opt out (persisted):
  `plugin:SetSetting("AutoConnect", false)`; toggle any time with the
  "Arena" toolbar button.
- **`ping` returns `pluginVersion`** — how an agent verifies which build the
  user actually has installed: `.\ab.ps1 ping` → `"pluginVersion": "2.0"`.
- **Known defect fixed:** `survey` read `Lighting.Technology` unguarded,
  which throws `lacking capability RobloxScript` on a plugin thread. Now
  pcall-guarded (assume other properties can too — guard reads in
  Studio-facing code).

Behaviour notes:
- `plugin:GetSetting("ArenaBridgeUrl"/"ArenaBridgeToken")` override the
  baked values if present (persisted per user; all local plugins in the
  Plugins folder **share one settings namespace**, so keep keys namespaced).
- `run_luau` runs via `loadstring` (local plugins get it), falling back to a
  temp `ModuleScript` in ServerStorage — don't re-research that.
- In run mode, see §1: only the server-side instance can poll.
- **Reading the dashboard pill:** `Waiting for Studio · last seen Ns ago` means a peer polled recently but went stale (Studio closed, or polling failing). The plugin DockWidget then shows “Bridge unreachable — N polls failing” in red, and Output logs the first poll failure plus every tenth (`poll failing…` — check `BRIDGE_URL`/port; `poll HTTP 401` is the token trap above). Plain `Waiting for Studio` (no “last seen”) means no peer has *ever* polled this bridge process: plugin not installed or not connected, wrong port, or HTTP permission denied in Studio's Plugin Management window.
- **Never publish this plugin** — it is a local, machine-private plugin.

---

## 8. First five minutes — checklist for a new agent

1. Read this file → `roblox-bridge/docs/OPS.md` → `AGENTS.md` (workflow + traps).
2. `curl -s -m 15 "$BRIDGE_URL/api/state?token=$TOK"` → branch per §0.
3. HANDS MODE: run the verification triad with the user (§4), get output.
4. Baseline: `drift_and_sync {mode:'check', localDir:'roblox-kit/modules',
   studioRoot:'ServerScriptService.GameSystems'}` — drift is the first thing to fix.
5. Every push follows the AGENTS.md workflow: write → `tools/luau-compile
   --binary` → `tools/check_globals.sh` → push → verify with `run_luau`
   returning JSON. Run `bash tools/fix-perms.sh` before the toolchain
   (workspace snapshots drop the exec bits). **Toolchain gotcha (updated
   2026-12-01):** the bundled `luau-compile`/`luau-analyze` are official
   Luau 0.744, rebuilt from the tagged source that day (the prebuilt
   `luau-ubuntu.zip` release asset redirects off the sandbox egress
   allowlist). Open-source Luau — through at least 0.748 — still has no
   bitwise operator tokens in its lexer, so `~`, `|`, `&` fail local
   compilation (they work fine in Studio). Keep avoiding bitwise ops in
   jobs (table-based XOR pattern: `jobs/drift_audit.lua`).
6. **Studio's Luau rounds large multiplies through double — decompose 32-bit
   hashes in jobs.** `(h * 16777619) % 2^32` with `h < 2^32` gives products
   ~3.6e16..7.2e16 (> 2^53): Studio rounds them to the nearest double before
   the mod. Measured 2026-10-07 (`jobs/hash_diagnostic.lua`): results
   off-by-one / off-by-three vs the exact integer values, so a naive FNV-1a in
   a job hashes live files differently than Python on the identical bytes —
   the first drift audit ("22 files drifted") was this, not real drift.
   `jobs/drift_audit.lua` uses the exact, still-fast decomposition
   `16777619 = 2^24 + 2^8 + 147`:
   `h = (h * 147 + h * 256 + (h % 256) * 16777216) % 4294967296` (intermediates
   < 2^41, exact in double). Rule of thumb: in any job, keep multiply products
   < 2^53.
7. After work: if the session is done, the user rotates the token
   (`python setup.py --rotate`) and stops the local server (or tunnel, if one is
   ever back). Nothing in the repo records session state — `bridge_state/` is
   gitignored runtime state, and the audit log is the record of what happened.

---

## 9. File map

| path | what |
|---|---|
| `CONNECT.md` (root) | this file. |
| `roblox-bridge/` | the bridge: `server.py`, `mcp_core.py`, `setup.py`, `arena_studio.py`, `ArenaBridge.lua` (the one canonical plugin), `ab.ps1` (HANDS MODE helper), `bridge.token`, `static/` (dashboard), `docs/OPS.md`, `tools/` (luau binaries + `check_globals.sh` + `fix-perms.sh` + `dashboard_harness.js`). |
| `roblox-bridge/bridge_state/` | gitignored runtime state: `tokens.json`, `audit.jsonl`, `bus.json`, `fleet.json`, `tunnel.json`. |
| `roblox-kit/` | the asset/module kit the bridge serves (`modules/`, `systems/`, `prefabs/`, `assets/` + `assets/asset-lock.json`). |
| `jobs/` | paste-ready operator jobs for HANDS MODE (`live_acceptance.py`, `drill_studio_kill.py`, `measure_tunnel_latency.py`). |
| `AGENTS.md` | workflow, traps, dead ends, security. |

One-time HANDS MODE setup the user pastes into their `roblox-bridge` terminal
(the agent should only have to ask for this once per machine):

```powershell
Set-Content -Path ab.ps1 -Encoding ascii -Value @'
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Cmd)
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $env:BRIDGE_URL) { $env:BRIDGE_URL = "http://127.0.0.1:8077" }
if (-not $env:BRIDGE_TOKEN) {
	$tok = Join-Path $here "bridge.token"
	if (Test-Path $tok) { $env:BRIDGE_TOKEN = (Get-Content $tok -Raw).Trim() }
}
python (Join-Path $here "arena_studio.py") @Cmd
exit $LASTEXITCODE
'@
mkdir jobs -ErrorAction SilentlyContinue
```

---

## 10. Sources (verified 2026-10-07)

- Plugin HTTP permissions (local plugins bypass the dialog):
  <https://devforum.roblox.com/t/introducing-plugin-http-permissions/493269>
- Rojo polls `127.0.0.1:<port>` from its plugin (same mechanism):
  <https://devforum.roblox.com/t/getting-data-from-port-for-plugin/649693>
- HttpService localhost limits: 2000/min edit mode, 500/min run mode;
  client instance in run mode cannot do HTTP:
  <https://devforum.roblox.com/t/plugin-localhost-httpservice-limit-affected-by-run-mode/3046079>
- Local plugins auto-run whenever the DataModel loads; shared settings
  namespace for local plugins:
  <https://devforum.roblox.com/t/studio-autorunning-a-plugin-within-the-local-plugins-folder/2008731>
- `plugin:GetSetting` / `SetSetting` persist across Studio close (JSON store):
  <https://developer.roblox.com/en-us/api-reference/function/Plugin/SetSetting>
- `ChangeHistoryService` `TryBeginRecording`/`FinishRecording` is the
  documented plugin undo pattern:
  <https://create.roblox.com/docs/studio/plugins>
- Official Roblox Studio Built-in MCP Server documentation:
  <https://create.roblox.com/docs/studio/mcp>
- `ScriptEditorService:UpdateSourceAsync` / `GetEditorSource` (>200 KB & open editor safe):
  <https://create.roblox.com/docs/reference/engine/classes/ScriptEditorService>
- `StudioTestService` programmatic Play Solo / Run Mode execution & `EndTest`:
  <https://create.roblox.com/docs/reference/engine/classes/StudioTestService>

---

## 11. Historical v3.0 Upgrade Snapshot — Full MCP Server + Multi-DataModel Routing + Zero-Drift Sync (2026-10-23)

> Historical v3.0 notes below describe that earlier state. Everything current lives in `roblox-bridge/`; the NightLoop tree and its bridge mirror were deleted in v6.1.0.

At that time, `roblox-bridge/` (and the mirror that no longer exists) was upgraded to **v3.0** (`PLUGIN_VERSION = "3.0"`, `SERVER_VERSION = "3.0.0"`, zero external pip dependencies):

### What was added & fixed in v3.0

1. **Dual-Transport Model Context Protocol (MCP) Server (`mcp_core.py` + `mcp_server.py` + `server.py /mcp`)**:
   - **`mcp_server.py` (`stdio` JSON-RPC 2.0)**: Supports both MCP newline-delimited JSON and LSP `Content-Length` framing; logs strictly to `stderr`. Auto-attaches over HTTP if `server.py` is already listening on `:8077`, or spawns an embedded HTTP bridge thread automatically if not — eliminating port conflicts when multiple clients connect simultaneously.
   - **`POST /mcp` on `server.py` (`Streamable HTTP`)**: Exposes the full 37-tool MCP server, 5 live resources (`studio://state`, `studio://peers`, `studio://console`, `studio://selection`, `studio://survey`), 2 resource templates (`studio://scripts/{path}`, `studio://instance/{path}`), and 4 workflow prompts over HTTP (`Authorization: Bearer <token>`, `X-Arena-Token`, or `?token=`).
   - **Read-Only Inspector Mode (`--read-only`)**: Server-enforced block against all mutating jobs and tool sub-actions.

2. **Multi-DataModel Routing (`edit` / `server` / `client`) & Silent Client RPC**:
   - Eliminates the v1.0 race where Edit and Play Server DataModels competed randomly on `/api/poll`. Every peer now registers its `peerId`, `dm` (`edit` vs `server`), `hasClient`, `playerCount`, and `placeId`.
   - In Play Solo / Local Server runs, the `client` plugin instance no longer calls `HttpService:RequestAsync` (eliminating client HTTP errors in Output). Instead, `server` creates an unarchivable `ReplicatedStorage.__ArenaBridgeClientRPC` (`RemoteFunction`), allowing `dm="client"` tool calls to run directly inside the live Client VM.

3. **Elimination of Historical Traps**:
   - **Token mismatch trap cured**: When `bridge.token` is missing in a fresh branch folder, `setup.py` and `ab.ps1` inspect `%LOCALAPPDATA%\Roblox\Plugins\ArenaBridge.lua` and recover the active token automatically before minting a new one.
   - **Windows `cp1252` UTF-8 trap cured**: Explicit `encoding="utf-8"` across every file read/write in Python plus UTF-8 console setup in `ab.ps1`.
   - **200 KB & open-tab script trap cured**: `ArenaBridge.lua` v3.0 uses `ScriptEditorService:GetEditorSource` and `ScriptEditorService:UpdateSourceAsync` with CRLF→LF normalization.
   - **Stale `ModuleScript` `require()` cache solved**: `replaceInstance = true` on `write_script` / `multi_edit`, `require_fresh` sandbox evaluation, and one-shot atomic `drift_and_sync(mode="push")`.
   - **Sub-2ms job completion**: Replaced `time.sleep(0.25)` polling loop in `server.py` with per-job `threading.Event` signaling.

### Fast HANDS MODE commands on Windows (`v3.0`)

```powershell
python setup.py --install-only                          # upgrade Studio plugin to v3.0 once, then restart Studio
.\ab.ps1 ping                                           # expect pluginVersion "3.0"
.\ab.ps1 check .\src                                    # local luau-compile + undefined-global check
.\ab.ps1 drift .\src ServerScriptService.App            # exact 53-bit-safe 32-bit FNV-1a diff
.\ab.ps1 sync  .\src ServerScriptService.App            # validate + snapshot + atomic 1-undo sync
```
