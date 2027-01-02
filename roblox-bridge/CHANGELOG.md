# Changelog

All notable changes for the Roblox Studio bridge are documented here.

Historical release entries retain the navigation labels used when those versions shipped. The current Control Center uses grouped section navigation; refer to the current README and Operations guide for present-day labels.

## 8.6.5 (2027-01-01)

### Added
- **One bridge per port** — `server.py` and `setup.py` now probe `GET /api/health` on the port they are about to use and refuse to start when a bridge already answers there, naming its version and the next port. Windows `SO_REUSEADDR` is a *share* flag, so a second bridge used to bind 8077 successfully and then race the first one for every request; the terminal would describe the older bridge's tunnel (for example "named tunnel connected, no hostname") while the flags just passed belonged to a process that might never answer. The listener now asks for `SO_EXCLUSIVEADDRUSE` and disables `SO_REUSEADDR` on Windows, so a second bind fails loudly. Unix behaviour is unchanged.
- **Placeholder hostname refusal** — the launcher's named-tunnel prompt no longer suggests `mcp.example.com` as a usable example: it asks for a hostname you already routed in Cloudflare and refuses `example.com` / `example.org` / `yourdomain.com` with the three clicks that create the route. `/api/tunnel` adds a warning when the configured name is a placeholder, and the withheld-URL message says that the exact hostname needs a Public Hostname route pointing at `http://127.0.0.1:<port>`.
- **Structured connector state (`/ready`, `/quicktunnel`)** — every cloudflared child now starts with `--metrics 127.0.0.1:<port>` (port claimed per child, documented range first) and the supervisor polls the child's own routes instead of inferring everything from log text: `/ready` gives `readyConnections` and `connectorId`, `/quicktunnel` gives the assigned Quick Tunnel hostname. `/api/tunnel` exposes `metrics` (`ready`, `readyConnections`, `connectorId`, `endpoint`, `polls`, `failures`) and `edgeConnectionsSource` (`metrics` or `stdout`). A hostname learned this way is still only a candidate: the public `/api/health` version gate is unchanged, and nothing unverified reaches `publicUrl`, `urlHistory` or `logTail`. The channel is optional; `BRIDGE_TUNNEL_METRICS=0` turns it off and the stdout path keeps working.
- **Transport capability reporting** — `/api/tunnel` now carries `quickTunnel`, a `limits` block (`provider`, `sse`, `maxInFlightRequests`, `stableHostname`, `uptimeGuarantee`, `documented`) and a `warnings` array, and the tunnel doctor adds a `tunnelLimits` check. Cloudflare documents that Quick Tunnels do not support Server-Sent Events and cap in-flight requests at 200, while this bridge serves MCP stream responses, `/api/events`, chat live updates and `subscriptions/listen` as SSE: those endpoints open and stay silent through a Quick Tunnel. `setup.py --tunnel` prints the note when a Quick Tunnel goes live, and the Operations panel shows the first warning beside the URL.
- **`docs/TUNNEL.md` §2.1 "no domain"** — the three paths that work without buying a domain: ngrok's free dev domain (stable per account, reused by `ngrok http`, managed by the bridge via `--tunnel-flavor ngrok`), Tailscale Funnel (`*.ts.net`, run by the operator, reported with `--public-url`), and the Quick Tunnel it replaces for SSE-dependent clients. Includes the two failure modes that look like "quick tunnel is broken": a leftover `~/.cloudflared/config.yaml` after a named-tunnel attempt, and UDP 7844 blocked with HTTP/2 blocked behind it. Also states the one case no tunnel fixes: a client whose egress is an allowlist.
- **`tools/start_named_tunnel.ps1`** — one Windows script for the named-tunnel path: validates the connector token shape (base64 JSON with `a`/`t`/`s`, so a pasted tunnel UUID is caught), normalises the hostname (scheme and path stripped, placeholders and dotless names refused), warns when the name does not resolve yet, refuses a port another bridge already answers on, and runs `setup.py --tunnel --tunnel-name <host>` with the token in `TUNNEL_TOKEN` so it never appears in argv. `-DryRun` prints the plan; `-Protocol http2` is the fallback when UDP 7844 is blocked.
- **`docs/TUNNEL.md`** — the transport model (outbound QUIC/UDP 7844 with an HTTP/2 fallback), quick vs named vs ngrok capability matrix, the connector metrics routes, verification recipes, symptom table and environment reference, with provider documentation links.
- **Native and typed-property animation authoring** — `build_animation_clip` validates bounded
  keyframe and property-track input and generates Luau for KeyframeSequence, CurveAnimation, or
  separate runtime property-track modules. Rig rotations are degree-based unless a 12-component
  CFrame is supplied. The generator supports the official `Action3`/`Action4` priorities,
  exact key-time grouping, scalar RotationCurveKey tangents, and KeyframeSequence-only Pose
  `Cubic`→`CubicV2` canonicalization. Optional Animator-targeted Studio preview loads and plays a
  native AnimationTrack; without `previewAnimator`, native preview only registers a temporary
  Studio clip ID. Neither path uploads a game Animation asset.
- **Offline animation-project data adapters** — reviewed Animora, Eclipse keyframe JSON, and
  extracted UIAnimator-style typed JSON projects can be normalized without installing or
  executing third-party plugins. MyAnimator remains reference-only, and no live privileged
  Eclipse bridge or unverified inserted-key Euler-angle-unit claim is included.
- **Designer and developer-time controls** — `ui_designer` adds bounded editable screen-layout
  documents, structured UI actions, preview/export, rasterized visual effects, and generated
  Roblox instance/logic source. The dashboard Designer and persisted developer-time/timer session
  controls use the same document and timer state; arbitrary script source is not accepted from a
  design document.

### Fixed
- **A requested tunnel flavor is that binary or nothing** — `--tunnel-flavor ngrok` on a machine where only cloudflared was installed kept the label `ngrok` while `binary` fell back to `cloudflared.exe`, so the supervisor ran `cloudflared.exe http 8077 --log stdout`, the child exited 1, and the console blamed ngrok for a command it never ran. `_detect()` now resolves both together: an explicit flavor searches only for its own binary and, when it is missing, reports `state=unavailable` with the installed alternative named ("cloudflared is installed at …: drop --tunnel-flavor ngrok to use it"), plus the new-terminal note, because a `winget install` only updates PATH for new windows. An explicit `--tunnel-binary` path still wins and takes its flavor from its file name when that name names a provider.
- **`--tunnel-name` no longer produces "no public hostname is configured"** — the startup banner checked "named tunnel, online, no `publicUrl`" before it checked "URL withheld pending public health", and those overlap: a named connector registers its edge connections seconds before the public health probe of the hostname succeeds, so for that window `publicUrl` is `null` by design. The console told operators who had just passed a hostname to go and pass one, and printed the wrong remedy. The withheld branch now comes first, and the "no hostname" branch additionally requires that the bridge knows of no hostname at all; the withheld text now says the exact hostname needs a Public Hostname route pointing at `http://127.0.0.1:<port>`.

### Changed
- **`--grace-period` is pinned to 5 s** (was cloudflared's 30 s default, which a 5 s terminate window turned into a kill). Override with `BRIDGE_TUNNEL_GRACE_PERIOD` (`500ms`, `5s`, `1m`; invalid values fall back).
- **`--edge-ip-version` is configurable** via `BRIDGE_TUNNEL_EDGE_IP_VERSION` (`4`, `6`, `auto`) and reported as `edgeIpVersion`. Current cloudflared builds default to `auto`, which can pick IPv6 for the edge and stall on IPv4-only egress.

### Validation and limits
- Offline generation, compatibility adapters, Python regression tests, generated-Luau syntax
  checks where the bundled toolchain is available, dashboard/chat harnesses, and documentation
  consistency checks are covered by `make ci`.
- These are not live Roblox Studio, visual playback, angle-unit, or asset-upload acceptance tests.
  No live Studio peer was available for this release; operator playback and upload checks remain
  separate.

### Compatibility notes
- The MCP surface grows from 135 to 137 tools with additive `build_animation_clip` and
  `ui_designer` tools. Existing tunnel changes add only additive `/api/tunnel` fields; the composed
  cloudflared command gains `--metrics`, `--grace-period`, and (only when configured)
  `--edge-ip-version`. Property-track modules are runtime adapters, not uploaded Animation assets.
  Operator pickup: pull, restart the bridge, and update/reinstall the Studio plugin. If your firewall
  blocks loopback `20241`-`20245`, the supervisor falls back to an ephemeral port and then to stdout
  parsing.
- Release stamps move to `8.6.5` across the Python bridge, standalone Studio plugin, mock Studio,
  launcher, CLI, current-release documentation, and tests. Historical release entries and dated
  connection notes remain unchanged.

## 8.6.2 (2026-12-28)

### Fixed
- **Named tunnel without a hostname no longer looks stuck** — when a `TUNNEL_TOKEN` is configured (flag or shell environment), `setup.py --tunnel` runs a *named* connector, which connects to the edge without ever printing a random quick-tunnel URL. Without `--tunnel-name <hostname>` the supervisor correctly reported `state=online` with no `publicUrl`, but the terminal collapsed that into "no public URL yet (this can take a few seconds)" forever. `setup.py` now warns at startup when a named token is configured without a hostname, `tunnel_pending_message` names the `named_no_url` state with its remedy (pass `--tunnel-name <hostname>`, or clear `TUNNEL_TOKEN` for a random quick tunnel), the watch loop prints the remedy when that state appears, and the tunnel remedy text gained the quick-tunnel escape hatch.

### Compatibility notes
- Release stamps move to `8.6.2` (bridge, plugin, mock, launcher, workflow, facility). No tool or schema changes. Operator pickup: pull, restart the bridge. If you wanted the random quick URL, run in a shell with no `TUNNEL_TOKEN` (`Remove-Item Env:TUNNEL_TOKEN` in PowerShell); if you wanted the named tunnel, pass `--tunnel-name <your-hostname>`.

## 8.6.1 (2026-12-27)

### Fixed
- **Studio 0.751+ HttpService literal-IP refusal** — current Studio builds reject `HttpService:RequestAsync` to literal private/reserved IPs (`127.0.0.1`, `[::1]`) with "Request to private/reserved IP addresses is not allowed" before any byte is sent; the filter is on the literal host, and the name `localhost` is allowed (confirmed December 2026 across Studio itself and multiple plugin projects shipping the same fix). The plugin now defaults to (and `setup.py` bakes) `http://localhost:<port>`; the bridge also listens on IPv6 loopback `::1` when bound to IPv4 loopback, so `localhost` resolving there first still connects; and a literal-IP bridge URL is now named in the plugin Output/widget (`pollIpBlocked`) with the remedy instead of a generic unreachable. `diagnose_connection` guidance updated to match.

### Compatibility notes
- Release stamps move to `8.6.1` (bridge, plugin, mock, launcher, workflow, facility). No tool or schema changes. Operator pickup: re-run `setup.py` from the folder whose bridge is running, restart the bridge (picks up the `::1` listener) and Studio once; the plugin log line now shows `http://localhost:<port>`.

## 8.6.0 (2026-12-27)

### Added
- **Token fingerprints on plugin polls (F1)** — every poll/result now carries `tf=`, an 8-hex diagnostic fingerprint of the baked-in token (`auth_core.token_fingerprint`, mirrored exactly in Luau where the rolling mix stays exact in doubles). The bridge counts rejected plugin polls and compares fingerprints (`pluginAuth` in `/api/health`, `/api/state`, `list_studios`): `diagnose_connection` and the dashboard pill name the mismatch (plugin presents one fingerprint, the bridge expects another — the plugin was installed by a different folder's `setup.py`), and a *matching* fingerprint is reported as a rotation race instead. Diagnostic only, never an auth input.
- **`setup.py --fix` / `doctor --fix` (I3)** — scans sibling checkouts (the folder's parent, `~/Downloads`, `~`), reports each `bridge.token` by fingerprint only (tokens are never printed), and copies this folder's token over the mismatching or token-less siblings so any folder's bridge accepts the one installed plugin. `doctor --fix` unifies only when this folder's token is the one the running bridge expects; otherwise it names the folder to run `setup.py --fix` in.
- **Async dashboard self-test (F2)** — `POST /api/self-test/start` returns `202` + taskId instead of holding one request for minutes; poll `GET /api/tasks/<id>`, cancel with `POST /api/tasks/<id>/cancel`. Cancel is cooperative: the suite stage polls a cancel event while waiting on its child process (killing it on cancel) and honours it between stages; the dashboard button drives the task flow with live elapsed time and a Cancel button. The legacy held `GET /api/self-test` still works; `run_bridge_self_test` gains an optional owner-only `cancel_event`.
- **Session recorder + offline replay (A2)** — opt-in `POST /api/recording` (or `ARENA_RECORD_SESSION=1|path`) records poll/queued/handed/result events with payloads, results and tokens stripped out, to `recordings/*.jsonl` (gitignored). `roblox-bridge/replay_session.py` replays a recording against a throwaway bridge with fake edit/server/client peers and asserts the handed-kind and ok sequences match, turning operator-only protocol checks into reproducible CI fixtures.

### Changed
- **Kit Jan-2027 deadline sweep (I4)** — `tools/check_kit_deadlines.py` (wired into `make ci`) fails on `GetProductInfoAsync` `.ProductId` reads (the field stops being populated 2027-01-21; use `.Id`), any `PlayerOwnsBundleAsync` reliance (server enforcement 2027-01-15), and unreviewed `.GameId` uses (non-sequential IDs from 2027-01-14), with `-- deadline-ok: <why>` marking reviewed lines. `ReceiptService` documents why its `receiptInfo.ProductId` reads are the unaffected `PurchaseReceiptInfo` field; the plugin's three identity-only `game.GameId` reports are marked reviewed.

### Compatibility notes
- Release stamps move to `8.6.0` (bridge, plugin, mock, launcher, workflow, facility). No new MCP tools (still 135) and no schema breaks: additive `pluginAuth` fingerprint fields, three REST routes (`/api/self-test/start`, `/api/tasks/...`, `/api/recording`), and the recorder endpoints.
- Operator pickup: re-run `setup.py` from the folder whose bridge is running (or `setup.py --fix` once to unify every sibling checkout), restart the bridge and Studio. The plugin's widget now reads CONNECTING/ONLINE/POLL FAILING from real poll outcomes, and rejected polls are named with both fingerprints in `/api/health`, `diagnose_connection`, and the dashboard.

## 8.5.0 (2026-12-24)

### Added
- **UI-structure de-slop** — `analyze_ui_structure` audits UI trees (inline `uiSpecs` in prefab/Studio node shape, or the live StarterGui tree under `includeStudio`) for generated-filler structure: 2+ `UIGradient` washes, emoji or placeholder/default copy ("TextLabel", "Lorem ipsum"), contrast below 4.5 (below 3.0 unreadable), rainbow-saturated fills, text over 90 chars, all-caps walls, `TextSize` under 12, tap targets under 28px, button clusters with no icons, HUDs over 12 text elements, and hand-placed sprawl with no layout class. Typed prefab values (Color3/UDim2 `__t`/`v` shapes) are parsed defensively; contrast is only judged when both colors are present on a mostly opaque background. Cross-viewport geometry remains `audit_ui_layout`'s job.
- **Code de-slop + sanity** — `analyze_code_slop` audits Luau snippets (`codeTexts`) and, under `includeStudio` with `scanScripts`, live Script/LocalScript/ModuleScript sources (bounded at 40 scripts): placeholder markers and empty function stubs (Tier 1), `while true` loops with no yield in the next 12 lines (Tier 1 freeze risk), 4+ leftover `print(` calls, emoji anywhere including comments, dead `if false/true` branches, comment walls, commented-out code, lines over 140 chars, nesting over 5, and string literals repeated 4+ times. Every snippet analysis carries a `sanity` block from `check_luau_source` (syntax result, undefined globals, toolchain backend, stated plainly as unavailable when no Luau binary exists on the machine).

### Changed
- Knowledge surface grows with the checks: new skill reference `references/ui-and-code-slop.md` (pattern tables, thresholds, fixes, workflow), SKILL.md section 5, anti-slop checklist sections 3-4, a UI/code section in `docs/DE_SLOP.md`, and DE-SLOPPER entry-prompt rules (audit UI trees before building, pre-flight Luau with `luau_check` plus `codeTexts` before shipping code). Additive output fields only (`codeAnalyses`/`codeSummary`, `uiAnalyses`/`uiSummary`, `studioScriptsScanned`); no new tools (still 135), no schema breaks.

### Compatibility notes
- Release stamps move to `8.5.0` (bridge, plugin, mock, launcher, workflow, facility).

## 8.4.0 (2026-12-24)

### Added
- **De-Slopper (tiered prose analysis)** — `de_slop_audit` now runs `analyze_prose_slop` over inline `texts` and live Studio UI strings: Tier 1 dead giveaways (sycophancy, chatbot residue, focal words: delve/tapestry/realm/meticulously), Tier 2 corporate and inflated tells (leverage-class verbs, seamless/robust, throat-clearing, emphasis crutches, significance inflation, vague attribution and declaratives, hedge stacks, binary contrasts, participle tails), Tier 3 weak signals (formal transitions, meta-commentary, copula avoidance, adverb and rule-of-three clusters, em-dash and negative-listing patterns). Per-text findings carry category, tier, count, line numbers and a one-line fix, plus tier hits, a weighted score (3/2/1 points), points per 1,000 words, and a clean/minor/clustered verdict in `proseSummary`. It measures pattern density, never authorship: one hit is minor, clusters are the problem.
- **Knowledge resources** — `docs/DE_SLOP.md` (what slop is, why models produce it, the three layers, false-positive discipline, sources) and three new skill references under `de-slop-and-visual-clarity`: `references/prose-lexicon.md` (tiered phrases with plain replacements), `references/structures.md` (binary contrasts, false agency, negative listings, rule-of-three, sandwich rhythm), and `references/before-after.md` (worked rewrites for dialogue, HUD tooltips, docs, commits, chat). Phrase and pattern lists adapted from stop-slop (MIT), the ai-slop-detector pattern catalogue, and slopbuster-style tiering; the Tier 1 focal-word list follows Kobak et al.'s excess-word research.

### Changed
- `sanitize_slop_text` strips leading sycophancy/throat-clearing openers (`Great question!`, `Here's the thing:`) in addition to dashes and filler connectors, reporting them in `openersStripped`; the `arena_entry`/`build_entry` prompts gain a DE-SLOPPER section teaching audit → rewrite → re-audit plus the five-dimension self-score (Directness, Rhythm, Trust, Authenticity, Density). No new tools (still 135); no schema breaks.

### Compatibility notes
- Release stamps move to `8.4.0` (bridge, plugin, mock, launcher, workflow, facility). `de_slop_audit` output gains additive fields (`proseSummary`, per-text `prose` analyses); `sanitizedTexts` entries gain `openersStripped`.

## 8.3.0 (2026-12-24)

### Added
- **`search_asset` (remote Creator Store search)** — queries `POST apis.roblox.com/toolbox-service/v2/assets:search` with the documented request shape: keyword, `assetType` (default Model) or taxonomy `categoryPath`, `userId`/`groupId` creator scope, tags/facets, price-cent bounds, verified-creators filter, `sortCategory`, and pageNumber/pageToken paging; responses are trimmed before returning. Requires an Open Cloud API key with Creator Store read access (`ROBLOX_OPEN_CLOUD_API_KEY` or `apiKey`) — the caveat vs the built-in server (which brokers Studio sign-in) is stated in the tool description and the error message. `search_assets` remains the offline no-key kit-registry search. Read-only.
- **`upload_image` (URL-batch upload)** — uploads 1–10 image URLs through the `import_image` pipeline (SSRF-guarded fetch, repo install with batch-de-duplicated names) with per-item failure isolation and a URL→result map. `publishVia` defaults to `open_cloud` when `ROBLOX_OPEN_CLOUD_API_KEY` is set, else local-only; `'studio'` publishes live via the plugin. Confirmation-gated alongside `import_image`.
- **`http_get` (docs-scoped fetch)** — HTTPS-only `create.roblox.com`/`developer.roblox.com` fetch over the `webtools` guarded path, returning plain text or up to 8 keyword excerpts (match count + windows) for pulling single facts out of long reference pages. `web_fetch` remains the general-web tool. Read-only.

Tools: 132 → 135. The ECOSYSTEM parity matrix rows for all three move from Partial to Have (with the API-key caveat recorded); what remains partial is official-only by construction.

### Compatibility notes
- Release stamps move to `8.3.0` (bridge, plugin, mock, launcher, workflow, facility). Three additive tools; no schema changes to existing tools.

## 8.2.0 (2026-12-24)

### Added
- **`character_navigation` (built-in parity)** — moves a running playtest's player character to a world position (`targetPosition {x,y,z}`) or an instance path (`targetPath`: BasePart position or Model PrimaryPart) via the Client Humanoid's `MoveTo`, with a WalkSpeed `speedMultiplier` (clamped 0.1–8) that is always restored afterwards. The call waits for arrival (within 3 studs), death, or the bounded budget (`timeoutSeconds`, clamped 5–120) and reports `arrived` / `reason` / `distance` / `durationMs` / start+end positions. Outside a playtest it returns an honest `not_playing` instead of pretending. Confirmation-gated alongside `simulate_input`; registered in the `studio` toolset. Tools: 131 → 132.

### Documentation
- **Built-in Studio MCP parity matrix** (`docs/ECOSYSTEM.md`) — every tool and platform feature on the official *Connect to the Roblox Studio MCP server* page diffed against this bridge with have / partial / missing-official-only verdicts. Closed as official-only (plugin API or StudioMCP-process auth required): AI generation (`generate_material`, `generate_procedural_model`, `generate_avatar`), `list_place`, `open_place`/`close_place`, and keyless Open Cloud. Open candidates recorded: remote `search_asset` (Creator Store search endpoint identified), URL-batch `upload_image`, docs-scoped `http_get` mode.

### Compatibility notes
- Release stamps move to `8.2.0` (bridge, plugin, mock, launcher, workflow, facility). One additive tool; no schema changes to existing tools.

## Unreleased

### Fixed
- **VS Code MCP configuration now works out of the box on every VS Code version** — `setup.py --write-mcp` (and the launcher's *Configure stdio MCP*) now write both dialects side by side: the portable root `.mcp.json` (`mcpServers`, preferred by current VS Code / Copilot Agent mode) and VS Code's native `.vscode/mcp.json` (`servers`, read by older VS Code). The generated stdio entry also gained `--auto-install-plugin`, so the first launch from the editor installs/syncs the Studio plugin and starts or attaches to the bridge by itself. Generated config files are gitignored because the HTTP variant embeds the bridge Bearer token. Walkthrough: `docs/VS_CODE.md`.

## 8.1.0 (2026-12-24)

### Added
- **MCP Apps views (SEP-1865)** — `capture_viewport`, `record_playtest_frames`, and `workflow_board` now declare `_meta.ui.resourceUri` pointing at self-contained `ui://arena/viewport.html` and `ui://arena/workflow.html` views (mime `text/html;profile=mcp-app`, advertised via the `io.modelcontextprotocol/ui` extension in `server/discover` and modern capabilities). Apps-capable hosts render the views in a sandboxed iframe beside the chat; the viewport view shows the captured image and refreshes through the host, the workflow view renders board lanes/agents and refreshes. Hosts without MCP Apps ignore the metadata and receive the standard text/image/structured results. Resources count is now 16. Templates are static HTML with no external references; all dynamic strings are set via `textContent`.

### Changed
- **Control Center CSS deduplication** — 11 exact-duplicate top-level rules (including the duplicated `:root` token block) removed by deleting the earlier copy of each pair, which is cascade-identical by construction; the later rule still wins. Near-duplicates with different declarations were left alone.
- **Direct-chat renderer rebuilt without `innerHTML`** — operator/agent messages are now DOM-built with `textContent` (structure, classes, and inline styles preserved). The remaining dashboard `innerHTML` sinks were audited in this pass: every interpolation of bridge/peer data already goes through `esc()` or `actData()` JSON encoding, so they stay as defense-in-depth rather than behaviour changes.

### Compatibility notes
- Release stamps move to `8.1.0` (bridge, plugin, mock, launcher, workflow, facility). No tool or schema changes; MCP Apps metadata is additive and ignored by non-Apps clients.

## 8.0.0 (2026-12-24)

### Added
- **Outbound webhooks** — operator systems can subscribe to bridge events (`task_created`, `task_claimed`, `task_completed`, `tunnel_online`) via `bridge_ops` actions (`webhooks`, `webhook_add`, `webhook_remove`, `webhook_test`) or `/api/webhooks`. Deliveries are POSTed JSON on a background thread with bounded retries (0s/2s/8s) and an optional HMAC-SHA256 `X-Arena-Signature` header; secrets live only in `bridge_state/webhooks.json` (0600-style atomic writes) and are never returned by the list route. URLs must be https (http allowed only on loopback). Delivery is sequential per bridge: a slow endpoint delays later ones by at most the retry budget.
- **`record_playtest_frames` motion capture** — bounded frame sequences (1–24 frames, optional interval) rendered offline from the Edit tree or the live Client tree during a playtest, with per-frame timestamps and SHA-256 hashes, saved PNGs + `manifest.json` under the bridge state dir, and optional first/last-frame images. This is the honest offline-render equivalent of the built-in MCP `video_capture`: the plugin has no video encoder, frames are software renders (not native pixels), and long captures take the existing MCP Tasks handle path.
- **`save_place` notes and statuses** — the tool now accepts a version-history `note` (passed to the plugin save call first, with a plain-call fallback) and returns official-style statuses (`Saved`, `NotNeeded`, `NeedsUserAction`, `Busy`, `Failed`) alongside the existing probe trail.
- **Control Center command palette and view preferences** — Ctrl/Cmd+K opens a fuzzy palette (jump to any section, refresh ops/policy/fleet/metrics, copy configs, toggle view prefs), plus density (comfortable/compact) and accent (blue/teal/amber) controls persisted in `localStorage`. Palette rows are built with `textContent` only.
- **`bridge_ops` feedback** — files a short report into operator chat (built-in `submit_feedback` parity), visible in the dashboard chat and audit trail.

### Performance
- **Gzip + compact JSON responses** — large HTTP responses (dashboard assets, the ~200KB `tools/list`) are gzip-encoded when the client sends `Accept-Encoding: gzip` and JSON is written with compact separators. Measured: dashboard JS/CSS/HTML 573KB → ~146KB on the wire; `tools/list` JSON shrinks ~5% from separators alone and ~85% gzipped. Clients without gzip support see identical bytes.

### Changed
- **The release is `8.0.0` everywhere** — bridge, plugin, mock, launcher, workflow and facility stamps. Python stamps now import from the single `_version.py` (tranche 3); `tools/emit_facts.py` and `arena_launcher.py` read it first, with the launcher keeping a legacy-literal fallback for older staged trees. Plugin and bridge must match major-minor-patch per the version matrix.

## 7.5.0 (2026-12-23)

### Added
- **Double-click Windows launcher** — added repository-root `Start Arena Bridge.cmd` and `Update Arena Bridge.cmd` with a stdlib menu for local, Cloudflare quick/named, and ngrok tunnels; Studio plugin installation; stdio/HTTP MCP configuration; diagnostics; tunnel status; and updates. Named-tunnel tokens are supplied through `TUNNEL_TOKEN` rather than process arguments.
- **Verified GitHub updater and rollback** — Git checkouts update only from clean `main` checkouts with matching remotes. ZIP updates pin a commit and verify every file against the complete Git tree blob hashes, or verify release ZIP sidecars and internal manifests. Updates compile and smoke-test the staged bridge on loopback before atomic per-file installation. Local tokens, MCP settings, and bridge state are preserved; failed replacement rolls back. An optional Windows task checks every six hours. See `docs/LAUNCHER.md`.
- **Live HTTP MCP configuration refresh** — when a supervised tunnel comes online, `setup.py` rewrites a requested HTTP MCP configuration with the verified public URL instead of leaving a stale local endpoint.
- **Curated anonymous browser and public YouTube MCP tools** — added nine bridge-side wrappers for public-page navigation/accessibility/screenshot, exact-label disclosure expansion, official YouTube Data API search, public metadata/captions, timestamped still frames through the public player (media segments may stream, but full video/audio files are not saved). Isolated Playwright and pinned transcript stdio sidecars run lazily behind an egress proxy; form submission, general clicks, uploads and non-read methods are blocked. `YOUTUBE_API_KEY` is environment-only and never passed to child sidecars. Generic stdio is registered, but an Arena-specific custom MCP hookup remains unverified; see `docs/WEB.md`.
- **Facility management loop** — expanded the Facility from a live workboard view into a manager-controlled day/quota experience. Abnormalities are real tagged AgentBus tasks with risk/work/motif profiles, structured subtasks and review criteria; existing tasks can be adopted without changing their current work. Managers set PE quota and end/start days manually; same-origin tabs synchronize browser-local state, and the recent closeout ledger exports as CSV. Loadout notes never alter AgentBus tasks or leases. Breaches require an adopted abnormality, reject duplicate open incidents without mutation, then block the source and release active leases before creating a critical suppression task assigned to an online agent. Sealing remains gated on suppression completion and approval. The chamber symbols are CSS-rendered abstract glyphs; no third-party art assets are bundled while reuse rights remain unverified.
- **Control Center rework and Quality Bench** — replaced the flat numbered tab strip with grouped, keyboard-operable navigation; added catalog filtering by tool name, description and argument fields; added a dedicated Quality Bench for bounded read-only local Luau, DataStore, PNG, WAV and localization audits plus caller-supplied runtime-sample comparisons; refreshed the Virtual Draft Studio workflow hierarchy and responsive layouts; corrected stale kit/tool counts and removed numbered-tab references from current documentation. Source/pixel/audio payloads remain unreturned, and static/runtime checks retain their explicit verification limits.
- **Virtual Studio release workflow** — compare drafts with bounded, content-hash-labeled structural diffs; fork candidates without stale receipts; hash-pin and confirm baseline restores; page a value-free instance inventory and source-free script inventory; resolve simple staged `ModuleScript` requires under source, time and result budgets; audit staged asset references against the local kit; run 20 source-redacted script security heuristics; generate, privately save, and verify source-free `arena-virtual-studio-manifest/1` evidence; and read back RBXLX bytes to verify stored size/SHA-256 receipts. Dashboard restore requires inspecting a diff for the selected pair first. Manifest checksums are not signatures; manifest creation does not re-read artifacts, while `verify_export` does not claim Studio/engine acceptance. Diff/restore remain local staged-JSON actions. Duplicate-name matches use sibling occurrence and can make duplicate reorders resemble field edits. Dependency findings are static heuristics, not a Luau parser or security certification.
- **Local Luau module graph audit** — added the independent, read-only `audit_luau_module_graph` tool for a selected `.lua`/`.luau` directory. It resolves simple same-line `script.Parent` / literal `WaitForChild` paths, reports unresolved/ambiguous/external/dynamic references and ModuleScript cycles, returns only relative paths and line/column metadata, and enforces file, byte, directory-entry, reference and time budgets. Symlinks are skipped; source is never returned. This is not Luau compilation or runtime validation.
- **Local Roblox API compatibility audit** — added the separate read-only `audit_luau_api_compatibility` MCP tool. Its curated rules catch common deprecated scheduler calls, Model pivots, ray/Region3 queries, raycast filter enum aliases and selected legacy BodyMover classes, with source-redacted relative-path findings and migration suggestions. It skips comments, is bounded and paginated, and explicitly does not claim to be a complete Roblox API database or engine validator.
- **Offline WAV quality audit** — added `audit_wav_quality` as a distinct read-only MCP tool. It scans bounded local PCM WAVs and reports duration, sample rate, peak/RMS dBFS, clipping, channel DC offset, and edge silence, with configurable review thresholds. It never returns audio bytes or absolute paths; compressed audio and unsupported WAV formats are reported rather than decoded. Metrics are not listening tests or upload certification.
- **Offline PNG asset audit** — added `audit_png_assets` as a separate read-only tool. It verifies bounded local PNG chunks, CRCs, zlib data and non-interlaced scanline framing, reports dimensions/color-mode/transparency metadata, and flags configurable dimension review thresholds. It returns no pixels or absolute paths; Adam7 and animated PNGs are reported unsupported, and threshold findings are not Roblox engine limits.
- **Local DataStore safety audit** — added `audit_datastore_safety` as a bounded, read-only Luau heuristic for direct store-like API calls that are not syntactically nested in `pcall`/`xpcall`, plus an advisory `SetAsync` concurrency review. Findings redact source and literal keys. It does not infer receiver types or wrapper behavior, prove persistence/session safety, or replace isolated Studio tests.
- **Pack-wide skill verification guidance** — added tailored `## Verification` sections to the 21 skills that lacked one and clarified limits in existing sections. A pack-wide regression now requires all 35 skills to end with one substantive, limitation-aware section; it validates documentation shape only, not live Studio behavior. Also corrected the `.rbxmx` example to keep `stripScripts=True` for untrusted imports.
- **Truthful `perf_audit` coverage** — use the plugin's descendant class histogram for whole-subtree part/mesh/model counts when internally consistent, and return explicit hierarchy/property coverage for the bounded instance scan. Missing or inconsistent summaries now produce `mobileVerdict: "unmeasured"` instead of a potentially misleading low result; partial property counts carry a coverage flag and warning. This remains a structural estimate, not runtime profiling; triangle and texture-memory fields remain unavailable.
- **Offline runtime sample comparison** — added the read-only `compare_runtime_samples` tool for caller-supplied Roblox profiling/Stats series. It validates bounded numeric inputs and matching scenario/device/runtime/player/graphics/network/profiler context, allows place-revision labels to differ, and reports descriptive min/median/nearest-rank-p95/max plus caller-threshold signals. It does not collect or authenticate samples, prove comparable conditions, or change `perf_audit`; see `docs/PERFORMANCE_SAMPLES.md`.
- **Shared Studio plugin handoffs** — `manage_plugin_handoff` exposes a bounded `ArenaBridge_Handoff` tag/Attribute contract and shared Selection transfer so other plugins can voluntarily consume selected Instances or JSON metadata. Publishing is a persistent place edit; the bridge explicitly does not enumerate, launch, or invoke other plugins or their private APIs. See `docs/PLUGIN_INTEROP.md` for the schema, sample consumer, safety notes, and limits.
- **Roblox localization CSV audit adapter** — `audit_localization` now accepts the existing caller-supplied entries shape or a read-only, bounded Cloud Localization Table CSV via inline text or a local `.csv` under approved import roots. It maps `Source`, optional `Context`/`Key`, and explicitly selected exact locale columns; reports duplicate non-empty keys and `Source+Context`, placeholder/format issues, mixes of documented numeric and `:translate` string specifiers, and physical CSV rows. It does not query Roblox Cloud, upload, edit the file, or validate translations/layout at runtime. See the updated `roblox-localization` skill and `roblox-bridge/README.md`.

### Fixed
- **Cloudflare quick-tunnel `429` recovery** — provisioning rate limits now produce `lastErrorCode: rate_limited`, a retry countdown, and an actionable remedy in the CLI/API/dashboard. The supervisor retains the current child's final diagnostic output without allowing exited output to publish a URL, then retries with a separate 30-second initial cooldown escalating to five minutes instead of the ordinary 1-second reconnect delay. Cooldowns survive stop/start and manual restarts, and the dashboard shows the live countdown.
- **Inspection cap accuracy and bounds** — `inspect_instance` now reports `childrenTruncated` only when there are actually more children than the returned cap, and clamps recursive depth and per-parent child limits even for direct REST jobs. The mock and boundary regression cover an exact-cap tree, one-over-cap truncation, and oversized requests.

## 7.0.0 (2026-12-05)

V7 release. Offline gates (checklist §0) all green; live Studio/tunnel acceptance
(checklist §1, B1–B7) recorded twice with verdict `pass` (8/8), including 5× 10-second
server-DM probes with zero `no_peer` races, truthful audit-correlated failures
(`no_peer` / `probe_timeout` / `peer_gone`), and a mid-probe Studio-stop kill drill.

### Added
- **V7 release gate runner** — `jobs/live_acceptance.py --v7-gate` automates checklist B1–B7 against a live Studio session with `--markdown-out`/`--json-out` and automatic token redaction; `make v7-plan` previews offline and verifies the bundled Luau toolchain.
- **Bundled official Luau 0.748** — checksum-pinned installer scripts now record SHA-256-verified binary hashes in `tools/luau-version.txt`; the bundled Linux executables are refreshed to 0.748 (B7 verifies).
- **Release packaging verification** — `build_release.py --verify/--verify-after` plus SHA-256 `stateSha256` backup integrity, symlink rejection, and mode-`0600` atomic bus persistence.
- **Read-only multi-edit plan** — `multi_edit(planOnly=true)` computes an ordered script-edit diff/hash/syntax preview and returns apply arguments pinned to the source hash; it does not write to Studio or create missing scripts.
- **QA task-551d87e8 follow-up note** — records local suite/task-path evidence and explicitly lists what still needs the operator's Place1/tunnel session; the referenced QA report itself was not present in this checkout.
- **Self-test timeout and truthful per-tool coverage** — the internal regression-suite timeout defaults to 600 seconds (maximum 900); tools without executed end-to-end fixtures report `not_measured` rather than false `fail`. Long-running modern MCP tools (`self_test`, test runners, and playtest scenarios) return a task handle immediately when their estimate exceeds the 90-second HTTP safety window; poll via `tasks/get`. Legacy clients retain the existing inline behavior.
- **V7 work-in-progress workflow metadata** — board responses now report page-scoped counts and explicit bounded truncation metadata after lane filtering; board schema and existing node/count fields remain intact.
- **Targeted operator directives (partial)** — direct chat accepts a recipient agent id, and targeted directives are isolated during poll/ack with persisted sent/delivered/acknowledged state. Legacy untargeted messages remain broadcasts.
- **Facility dashboard (early preview)** — added a separate bus-backed visualization tab with explicit simulated-motion disclaimer, reduced-motion and pause controls, search, and operator directive composer. Not a completed Facility acceptance implementation.
- **Public intent participation contract** — all six entry briefs now request deliberate public updates and targeted directive handling; hidden reasoning is explicitly excluded. The new `agent_bus` action `public_intent` requires a registered agent identity and labels the authored message explicitly for Facility; ordinary agent chat is not presented as intent.
- **Versioned bus backup utility** — `arena_studio.py bus-backup export|import <basename>` supports a bounded versioned JSON backup of coordination state (credentials excluded); import defaults to dry-run and requires `--apply` to atomically restore. Applied restores preserve an existing target in a mode-0600 `.pre-restore` file and refuse to clobber an existing rollback copy; `bus-backup rollback [--apply]` previews or restores that local snapshot while preserving a `.post-rollback` redo copy.
- **Task orchestration fields (partial)** — tasks accept bounded acceptance criteria and reject missing dependencies and dependency cycles on update.
- **Workflow templates and search (partial)** — read-only template discovery exposes implementation, audit, review, and playtest task defaults; board filtering searches bounded task text before pagination.
- **Workflow offset pagination** — board query accepts a bounded offset and returns `nextOffset`; Canvas now surfaces partial results and supports previous/next task pages while preserving server-side search.
- **Work packages (early implementation)** — workflow actions now export/import bounded `arena-work-package/1` briefs with criteria and reference context. Canvas task inspector exports JSON and validates chosen packages before an explicit create-task step. Import previews by default; imported instructions are never executed and dependency references are not implicitly linked.
- **Doctor output** — CLI doctor now prints a human-readable summary by default, with `--json` retaining machine-readable output; reports local Python/storage observations and labels tunnel state untested instead of probing or mutating it.

### Changed
- **Lease safety** — claims/renewals are bounded to 1–3,600 seconds; stale renewals/completions are refused, and release requires the unexpired owner. Existing consumers depending on stale-owner completion/release must claim again.
- **Tunnel URL history** (`urlHistory`) — the supervisor now persists a capped
  (10-entry) history of every public URL it adopts, with `firstSeen`, `lastSeen`
  and an adoption `count`, in `bridge_state/tunnel.json`. Survives restarts;
  exposed in `GET /api/tunnel`, the new `POST /api/tunnel {"action":"history"}`
  (read scope), and the Ops tab's "Recent URLs" line.
- **Rolling latency window** — the last 50 `/api/health` probe latencies are
  summarised in `health.latency` (`samples`, `minMs`, `avgMs`, `p50Ms`, `p95Ms`,
  `maxMs`; nearest-rank percentiles) alongside the existing last-probe
  `latencyMs`. `health.probes` counts probes and `health.versionMatch` reports
  whether the bridge answering through the tunnel runs the same version as the
  tunnel manager (a stale-tunnel detector); `health.lastOkAt` timestamps the
  last good probe.
- **Probe on connect** — a public URL scraped from the child (or a named-tunnel
  edge registration) is probed immediately instead of only after the first
  20 s interval. Set `BRIDGE_TUNNEL_PROBE_ON_CONNECT=0` (or
  `probe_on_connect=False`) to disable.
- **Named-tunnel token log redaction** — the token is scrubbed to
  `[redacted-token]` from supervisor output before lines reach the in-memory
  `logTail` the dashboard renders.
- **`bridge_ops` `tunnel_history`** (read-only) — the URL-rotation history plus
  health/latency snapshot over MCP and the direct-dispatch bus; added to the
  read-only action set. `tunnel_probe` was already documented but missing from
  the `bridge_ops` action list in `docs/OPS.md`; both are listed now.
- **`arena_studio.py tunnel history`** — CLI passthrough for the new action.
- **`BRIDGE_TUNNEL_HEALTH_INTERVAL`** — probe cadence override in seconds
  (2–600, default 20); invalid values fall back to the default.
- Test suite grows from 308 to 312 tests: a cascade regression test that fails if either
  stylesheet loses its `[hidden]` guard or gains an `!important` display that outranks
  it; the tunnel/bootstrap contracts (a supplied `--token` is never discarded, a tokened
  bridge may publish, and a bootstrap ticket is loopback-only, single-use and 60 s);
  plus two dashboard-harness checks (29 total: no live full-page overlay over the
  dashboard, and the handoff panel mirrors empty/loaded/stale state) and three chat-UI
  checks (guard present, nothing outranks it, embedded overlays contained).
- The local console no longer needs `bridge.token` pasted in by hand. It asks
  `/api/local-bootstrap` for a **one-shot, loopback-only ticket** (60 s, single
  use, minted and redeemed only for a loopback navigation of this console on this
  exact Host:port) and trades it for its own credential. A ticket is not a
  credential: `/api/local-boot` still returns `"token": ""` to any anonymous
  caller, no limited caller ever sees the owner token, and a tunnel/LAN page is
  refused outright, so it still asks the operator to paste the token.

### Changed
- **Tunnel reconnect backoff** is now decorrelated with ±25% jitter so bridges
  restarting together do not reconnect in lockstep; the 30 s cap is unchanged.
- Test suite grows from 254 to 258 tests (new tunnel latency/history/redaction/probe-on-connect,
  named-edge adoption, version-match and read-scope contracts).

### Fixed
- The immediate post-connect probe and the periodic prober no longer
  double-count failures: `_probe_once` now stamps `_last_health`, so the
  supervisor will not re-probe inside the same interval.
- **The dashboard could not be clicked.** `hidden` is a UA rule (`display:none`), so any
  component rule that sets `display` outranks it. `chat.css` styled `.modal-backdrop` as
  `position:fixed; inset:0; display:flex` — a full-screen element that stayed painted
  while carrying `hidden` and swallowed every pointer event over the pane. Both sheets
  (`chat.css`, `dashboard.css`) now carry one unconditional
  `[hidden] { display:none !important }` guard; in the dashboard the same flaw was
  painting the workflow composer open over the canvas, echoing stale workflow inspect
  bodies, and pinning the "no agents yet" empty state on top of live cards. An embedded
  chat pane also keeps its own fixed overlays inside its box (`body.is-embedded`), so it
  cannot cover the host dashboard.
- **The prompt handoff had no visible affordance.** The Prompts tab now carries an
  explicit *Copy to Arena* panel: a button that copies the selected prompt, a plain link
  that opens Arena in a new tab, a label naming which prompt is loaded, and a readonly
  text box holding the exact text. The box is the fallback — `navigator.clipboard` is
  unavailable outside a secure context and refused in some frames, and the old code
  swallowed that failure, so *Copy Prompt* could appear to do nothing. Copying follows
  the card you clicked instead of always handing over prompt 1, and a blocked or empty
  copy now says so.

## 6.5.0 — Workflow canvas, push/pull agent control, image → mesh → skinned rig
- **`setup.py --tunnel` printed no cloudflare URL.** v7.0.2 made auth opt-in with
  `no_auth=not bool(args.auth)`, which discarded a credential the caller had
  *supplied*: `setup.py` always passes `--token <bridge.token>`, so the bridge
  started "token DISABLED (open admin)", and `tunnel_action` then refused to
  publish an unauthenticated bridge ("Refusing to expose the bridge publicly
  without a token"). The supervisor was never started, so the terminal showed
  `Tunnel: starting supervised cloudflared tunnel…` and then nothing — no URL, no
  MCP endpoint, no error. Resolution is now explicit: `--no-auth` wins, then a
  supplied credential (`--token` / `BRIDGE_TOKEN` / an existing `bridge.token`),
  then `--auth`, then open. A supervisor state that is neither online nor failed
  is also reported now instead of passing in silence.

### Added
- **Workflow canvas** (Control Center **Workflow**, `GET`/`POST /api/workflow`, `workflow_core.py`). One
  board for every agent and task the bus knows about:
  - **lanes** — queued / active / blocked / needs-review / done, derived from the task
    status and its review state, so the board and the canvas cannot disagree about what
    "open" means;
  - **edges** — `assigned` (agent → task), `created` and `depends_on` (task → task), drawn
    as SVG under the cards; a dependency that is not on screen is dropped rather than
    drawn to nowhere;
  - **push** — `push_task` (title, detail, assignee, priority, tags, dependencies, and an
    optional operator directive that is also sent over the chat channel), `push_directive`
    (one agent or everyone, pinnable), `assign` and `claim`;
  - **pull** — `pull_result` takes a finished task's result and artifacts off the board
    (recorded as `pulledAt`/`pulledBy`, never a status change, so a pull cannot silently
    complete work), and `review` records `approved` or `changes_requested`, which reopens
    the task as `todo` for its assignee;
  - **KPIs, scorecard and brief** — `scorecard` reports claimed/completed/cancelled,
    changes requested, pulls and average/median cycle time per agent; `brief` renders the
    whole board as markdown, plain text or a self-contained HTML page (writes are confined
    to `bridge_state/reports/`).
- **`workflow_board`** (tools 108 → 109) — the board, scorecard and the whole push/pull
  loop as one MCP tool; read-only for `board`/`scorecard`, write-scoped for everything else.
- **`workflow_brief`** (tools 109 → 110) — the board as a standup document a human can
  paste into a handoff note.
- `static/workflow_canvas.js` — a dependency-free canvas: drag-to-place cards remembered in
  `localStorage`, lane filter, search, zoom/fit, pan, a 2.5 s refresh that stops when the
  tab is hidden, an inspector that pushes, pulls, assigns, claims, approves and sends work
  back, and a tray of pulled results. `tools/dashboard_harness.js` loads it in the stub DOM
  and checks the layout model, escaping, wiring and lazy mount (20 checks).
- `docs/WORKFLOW.md`; `test_workflow_core.py` (22 tests) covering the model, the push/pull
  loop, the brief, the HTTP scopes and the MCP wiring; `make workflow-test` runs it.

### Fixed
- `import_ui_from_web` matched `<pre>` as a `<p>`: without a word boundary after the tag
  alternation, one `<pre>` block swallowed every sibling up to the next `</p>`. The
  dashboard page converted 127 "elements" instead of 224, and any page with a `<pre>` lost
  most of its text. Caught when the canvas added a `<p>` after one.

### Changed
- Version 6.1.0 → 6.5.0 across the bridge, MCP server, plugin (`ArenaBridge.lua`), mock
  Studio, auth/bus/gate/telemetry/tunnel stamps, `setup.py` and the docs. The plugin
  version matrix gains a 6.5.0 entry and keeps 6.1.0 as `legacy_supported`.

- **`image_to_mesh`** (tools 107 → 108). Rebuilds one image as a closed, skinnable Roblox
  mesh, offline and deterministically:
  - **mask** — `alpha`, background keying or luma (auto picks alpha when the image has
    transparency), trimmed to the subject and mirror-symmetrised into an occupancy grid;
  - **reconstruct** — `shape: auto|limbs|inflate|relief|loft|lathe|extrude`. `limbs`
    (the default for upright figures) thins the silhouette to a medial axis and sweeps a
    tapered tube along each branch with rotation-minimising frames; the plate modes puff
    the silhouette, the revolutions cover vessels and props;
  - **rig** — `rig: auto` gives an upright figure an 18-bone skinned humanoid skeleton
    (Root/Hips/Spine/Chest/Neck/Head, arms and legs) with at most three inverse-distance
    influences per vertex, normalised to 1 and restricted to the nearest bone and its
    immediate neighbours; wide silhouettes stay static;
  - **sinks** — files (OBJ + MTL + mask PNG + preview + manifest, no peer needed) or one
    `execute_luau` job that builds the MeshPart, its bones (`AddBone` with the bind-pose
    CFrame in mesh-local space), `SetVertexBones`/`SetVertexBoneWeights`, mirrored `Bone`
    instances and an `AnimationController`/`Animator` — one Ctrl+Z for the whole result.
    Status is `created_skinned`/`created`/`editable_mesh_unavailable`/`unverified_response`
    /… exactly as `generate_mesh` reports it.
- `imagemesh.py` (stdlib only) holds masking, reconstruction, rigging, the mask PNG writer
  and the Luau builder; `image_to_mesh_tool.py` is the tool body; `test_imagemesh.py`
  (40 tests) covers masks, closures, determinism, classification, weight invariants,
  Luau compilation for both rigs, and every file/studio sink and fallback. Docs:
  `roblox-bridge/docs/IMAGE_TO_MESH.md`. `make image-test` runs it; it is part of
  `make test`/`test-fast`.
- **Texturing is explicitly not part of this stage.** Each part gets one material and the
  image's average colour; the manifest records an eight-colour palette and
  `texturing.state = "deferred"` so a later UV/texture pass has an input.

### Changed
- `meshgen.render_preview_png` now tests depth with a larger-is-nearer z-buffer and lights
  from the camera side. The old convention drew the *far* surface of a thin object and
  shaded front faces as cavities, which only looked plausible on convex props.

## Unreleased — procedural mesh generation

### Added
- **`generate_mesh`** (tools 106 → 107). Turns a kind, seed and detail level into a
  deterministic, closed, outward-wound low-poly prop — `rock`, `crystal`, `stalagmite`,
  `tree`, `bush`, `mushroom`, `crate`, `barrel`, `column`, `arch`, `fence_post`, `coin` — and
  sends it to one of two sinks:
  - **files** (`mode='file'`, or any mode with no writable peer): Wavefront OBJ + MTL,
    metadata JSON and a flat-shaded preview PNG under `bridge_state/meshes/`, with a
    SHA-256 of the OBJ and a `geometryHash` of the geometry. No Studio, no network.
  - **Studio** (`mode='studio'`/`'auto'`): one `execute_luau` job (one undo step) that
    builds a `MeshPart` per group with `AssetService:CreateEditableMesh()` +
    `AssetService:CreateMeshPartAsync(Content.fromObject(mesh))`, per-face normals, material,
    colour, collision/render fidelity. The generated Luau is syntax- and undefined-global
    checked on the bridge host *before* it is sent. A build without the API returns
    `status: "editable_mesh_unavailable"` and the OBJ remains the fallback; a response with
    no mesh status is reported as `unverified_response`, never as success.
- `meshgen.py` (stdlib only) holds the geometry engine, OBJ/MTL writer, PNG preview
  renderer and the Luau builder; `test_meshgen.py` covers closure, winding, determinism,
  OBJ/MTL agreement, PNG structure, Luau compilation for all twelve kinds, and every
  tool sink/fallback. Docs: `roblox-bridge/docs/MESH.md`. `make mesh-test` runs it, and it
  is part of `make test`/`test-fast`.

## 6.1.0 — Security hardening, REST/MCP gate parity, dashboard extraction, and NightLoop removal

### Security (P0)
- **Confirmation-gate parity across transports (`P0-S1`).** The `--require-confirm`
  human-in-the-loop gate used to wrap only the MCP `tools/call` path. The decision now
  lives in `BridgeState.enqueue_job()`, the single chokepoint both transports feed, so a
  write-scoped token can no longer enqueue `run_luau` over `POST /api/jobs` with the gate
  on. `POST /api/jobs` answers `403` with the pending `requestId` and accepts
  `{"confirmation": {"requestId"|"stateToken"}}` on retry. `run_luau`, `execute_luau` and
  `probe` joined `CONFIRM_GATED_TOOLS`, and `mcp_core.job_kind_is_read_only()` routes every
  REST job kind through `is_tool_call_read_only()` — the same argument-aware oracle the MCP
  path uses — instead of a job-type string list. A client can no longer answer its own
  confirmation either: `elicitation_capable` is read from per-request `_meta`, which the
  *caller* writes, so accepting `inputResponses` from it let a prompt-injected agent approve
  its own `execute_luau`. Client answers are now refused by default
  (`reason: client_answers_disabled`, with the operator command in the message) and an
  operator who runs a host that genuinely elicits can opt back in with
  `BRIDGE_TRUST_CLIENT_ELICITATION=1`; `ConfirmGate.status()` reports which policy is in
  force. `gateCleared` is likewise never read from a request body — it is set only from the
  in-process MCP call context — so a REST caller cannot claim the dispatcher already cleared
  the gate.
- **No more owner-token disclosure (`P0-S2`).** `GET /api/plugin/download` is now
  `admin`-only and bakes a short-TTL (`BRIDGE_PLUGIN_TOKEN_TTL`, default 24 h) write-scoped
  token minted for that download, recorded in the audit log — never `bridge.token`.
  `GET /api/local-boot` still returns the boot payload but withholds the credential unless
  the caller is admin, and says so via `tokenWithheld`. `?token=` is accepted only on
  `/api/poll` and `/api/result` (the two routes the Studio plugin calls, where
  `HttpService:RequestAsync` cannot be relied on to send headers); every other route,
  including `arena_studio.py`, is header-only. The dashboard's `EventSource` now redeems a
  one-shot 30 s ticket from `GET /api/sse-ticket` instead of putting a token in a URL.
- **Dashboard XSS closed (`P0-S3`).** `esc()` escaped only `& < >` and was interpolated
  straight into inline `onclick` attributes, so a peer id containing `'` escaped the
  attribute and executed attacker JS against the admin token in `localStorage`. `esc()` now
  escapes `& < > " ' \``, the dashboard emits **zero** inline event handlers (133 static and
  33 generated sites converted to `data-act` / `data-args` resolved by one delegated
  listener), and every HTML/JS/CSS response carries
  `Content-Security-Policy: … script-src 'self' … frame-ancestors 'none'`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Cross-Origin-Opener-Policy`.
- **Path and URL confinement (`P0-S4`).** New `mcp_core.safe_local_path()`,
  `safe_import_path()` and `safe_url()` are now the only way a tool argument reaches the
  filesystem or the network. `import_image` no longer accepts `repoAsset: "../registry.json"`
  or `imageUrl: "file:///etc/hostname"`, and `saveFile` / `outputFile` on `render_offline`,
  `capture_viewport`, `screenshot_gui`, `export_rbxmx` and `export_place_rbxlx` cannot write
  outside an allowed import root (`BRIDGE_IMPORT_ROOTS` extends it). `safe_url` also refuses
  loopback/link-local/private/metadata hosts, closing SSRF against the bridge itself.
  `safe_local_path` *refuses* an absolute path (`/etc/passwd`, `\\server\share`,
  `C:\Windows\win.ini`) instead of silently rebasing it under the root, which used to hand
  back a contained path that was not the path the caller asked for. A sweep of all 100 tool
  schemas for file-shaped arguments found six more unconfined sinks, each a different
  primitive, and all now go through the same helpers: `agent_bus {action:"export", path}`
  (write anywhere), `drift_and_sync {localDir}` in pull mode (write anywhere),
  `luau_check {path}` and `audit_network_security {localDir}` (read anywhere and quote it
  back), `import_images_batch {directory,files}` (read anywhere), and
  `open_cloud_action {placeFile}` (read anywhere, then upload it to Roblox with the
  operator's API key). `image_pipeline`'s generated `Assets.lua` now escapes every
  interpolated key and value as a Luau string literal, so a filename containing `"` cannot
  inject code into a module Studio `require`s — and a lock-file row with no `relPath` no
  longer aborts the import with `KeyError`.
- **Safe defaults (`P0-S5`).** `--host` defaults to `127.0.0.1`; binding a non-loopback
  address prints a warning. A first run with no credential anywhere now generates
  `bridge.token` at mode `0600` instead of coming up in open-admin mode; open mode requires
  an explicit `--no-auth` (or `--no-generate-token`) and is written to the audit chain. The
  demo literal `arena-demo-7f3a` is defined once (`auth_core.PLACEHOLDER_TOKEN`), refused by
  `TokenStore.authenticate()`, and `setup.py` refuses to bake a plugin with it.
- **Kit source is no longer public (`P0-S6`).** `GET /api/kit/catalog` bypassed `_require`
  entirely, so an unauthenticated caller could read full module source
  (`?item=NetworkGuard`). Kit *metadata* stays public (the kit is CC0 and the dashboard
  gallery renders without a token); only `item=` and `section=` — the two queries that return
  source — require `read`. A category listing returns name/path/bytes even at
  `format=full`, so gating it would have broken the gallery without protecting anything.
  `auth_core.READ_ONLY_PATHS` / `ADMIN_PATHS` were dead code and are now the written-down
  route policy: `server.py` raises every request's required scope to the declared floor, so a
  new `/api/*` route that forgets `_require(...)` still gets its declared scope enforced.
  The tables are also honest now — a public prefix wins over a `read` entry (`/api/health`
  was declared read-only while its handler never called `_require`), three declarations for
  routes the server does not dispatch were dropped (`/api/fleet`, `/api/audit/verify`,
  `/api/kit/model`), and routes whose scope depends on the query or the peer
  (`/api/kit/catalog`, `/api/local-boot`, the kit binary routes, `/mcp`) are listed in
  `ROUTE_DECIDES_PATHS` instead of being given a floor they do not honour. A test walks every
  route as an anonymous *cross-site* caller — the header
  `_is_local_convenience_request()` uses to spot a hostile web page talking to localhost — and
  fails if anything outside those lists answers without a credential.

### Changed
- **The dashboard moved out of Python (`P4-D1`).** `dashboard_html()` was ~3,000 lines of
  HTML/CSS/JS inside a Python raw string. It is now `roblox-bridge/static/{index.html,
  dashboard.css,dashboard.js}`, served from `/static/` through a filename whitelist, with
  Python substituting only the version stamp. This is what makes the strict
  `script-src 'self'` CSP possible and cuts ~168 KB from `server.py`.
- `arena_studio.py` sends `X-Arena-Token` only; the redundant `?token=` append is gone.
- The dashboard's six kit calls (`/api/kit/catalog`, `/api/kit/cloud-icons`,
  `/api/kit/viewport-preview`) go through `apiFetch`, so they carry the token and surface the
  auth banner instead of rendering an empty gallery; `downloadPluginFile()` fetches the plugin
  as a `Blob` rather than opening `/api/plugin/download?token=…` in a new tab.
- New `roblox-bridge/tools/dashboard_harness.js`: a dependency-free Node harness that loads
  `static/dashboard.js` into a stub DOM and checks the XSS contract (`esc()` coverage, hostile
  peer data rendered inert, every `data-act` resolving, no token in a URL). Run
  `node tools/dashboard_harness.js`; it exits non-zero, and restoring the pre-6.1.0 `esc()`
  plus one inline `onclick` makes it fail with the original exploit string.
- `test_bridge_mcp.py` gained `TestV61SecurityHardening` (25 tests) covering each P0 item
  end-to-end against a live server: gate parity across both transports, the credential sweep
  over every route, the path/URL confinement sweep over every file-shaped tool argument, the
  CSP and static-asset policy, and the declared route policy — plus `TestV61ManifestIntegrity`
  and `TestV61SnapshotRestore` for the P1 reliability work below. Suite total 117 → 152.
- Plugin version matrix gained a `6.1.0` "current" row; `6.0.0` moved to `legacy_supported`.
- **Reliability surface (`P1`).** `reap_jobs()` now returns `{recovered, timedOut,
  crashLoops}`; `fleet_snapshot()` gained `fleetLoadWarning`; `read_scripts` results gained
  `name` and `parent` (plugin *and* mock peer); `manage_snapshots(action="restore")` gained
  `stopOnError`/`dryRun` and returns `results`/`failedCount`/`notAttempted`;
  `update_repo_asset_manifest()` gained `check=True` and returns `checked`/`drift`/`ok`/
  `written`; new metric counters `bridge_jobs_crash_loop_total` and
  `bridge_http_rejected_total`; new env knob `BRIDGE_MAX_CONCURRENT_REQUESTS`.

### Fixed
- `BridgeState._gate_principal_ok()` did `from confirm_gate import same_principal`, but
  `same_principal` is a `ConfirmGate` **staticmethod** — so the branch that compares
  principals on a `confirmation.stateToken` retry raised `ImportError` instead of enforcing
  the self-approval ban.
- `update_repo_asset_manifest()` raised `KeyError: 'relPath'` on a lock-file row written
  before that field existed, which aborted the whole image import; such rows are now emitted
  with an empty `relPath`, and rows with neither a cloud nor a local URI are left out of
  `Assets.lua` instead of being emitted as `key = ""`.

### Reliability (P1)
- **A crashing peer could hold a job hostage forever (`P1-B1`).** `reap_jobs()` requeued an
  orphaned job every time it saw one, with no ceiling: a Studio that claims a write and dies
  on it — a place that crashes the plugin, a script that kills the peer — was requeued
  forever, burning a claim cycle each time and never telling the caller anything. Orphan
  recovery is now capped at `max(2, maxRetries + 2)` *claims*. Past the cap the job fails with
  `peer_crash_loop after N attempts: peer X took the job and stopped responding each time
  (cap M)`, its waiter is woken with that error instead of hanging until the client gives up,
  and the outcome is emitted (`job.crash_loop`, level `error`), audited (actor `reaper`) and
  counted (`bridge_jobs_crash_loop_total`). `reap_jobs()` returns
  `{recovered, timedOut, crashLoops}`. The two job counters also have one owner each now:
  `attempts` is incremented only on the claim path (`complete_job` had a dead
  `attempts = int(job.get("attempts") or 0)` read that never wrote anything back) and
  `requeues` counts recoveries only, so `requeues == attempts - 1` instead of drifting.
- **A truncated `fleet.json` silently reset every pin and label (`P1-B4`).** `_save_fleet()`
  wrote the live file in place, so a kill or a full disk mid-write left a partial file that
  `_load_fleet()` swallowed with a bare `except: pass` — the next start came up with default
  pins and no hint that an operator's routing choices had been lost. Saves now go to
  `fleet.json.tmp` + `os.replace()`, loads distinguish "no file yet" from "unreadable", and an
  unreadable file is quarantined as `fleet.json.corrupt-<unix ts>` rather than overwritten, so
  the evidence survives. The condition is recorded on `fleet_load_warning`, returned as
  `fleetLoadWarning` by `fleet_snapshot()`/`GET /api/fleet`, and emitted as `fleet.load_failed`
  / `fleet.save_failed` warnings instead of disappearing.
- **A chunked or oversized body was read as `b""` and dispatched as a no-op (`P1-B5`).**
  `_read_body_raw()` returned empty bytes whenever `Content-Length` was absent, so a
  `Transfer-Encoding: chunked` POST reached the routes as `{}`: `POST /api/jobs` answered a
  confusing `400` about a missing `type`, and `POST /api/confirmations` without a `requestId`
  silently did nothing at all — an approval that looks accepted and never happens. Chunked
  bodies are now refused with `411` and a message that names the fix. `Expect:
  100-continue` is answered only *after* the declared size is checked, so an oversized body is
  rejected before it is uploaded instead of after, and a malformed `Content-Length` on such a
  request is a `400` rather than a guess. Finally, `ThreadingHTTPServer` spawned a thread per
  connection with no ceiling (and several SSE streams could be held open indefinitely), so
  `BoundedThreadingHTTPServer` caps in-flight requests — default 64, override with
  `BRIDGE_MAX_CONCURRENT_REQUESTS` or `create_http_server(max_concurrent_requests=…)` — and
  refuses the excess immediately with `503` + `Retry-After: 1`, counting
  `bridge_http_rejected_total` and emitting at most one `http.saturated` warning per second so
  a flood cannot drown the event stream it is being reported to.
- **The asset manifest was written in place, and only after the bytes it indexes (`P1-B3`).**
  `asset-lock.json` and `modules/Assets.lua` were rewritten directly, so a crash between the
  two — or the `KeyError` above — left a truncated manifest that the next import parsed as
  empty and Studio `require`d as broken Luau; repo images and audio were written the same way,
  so a half-written PNG could be indexed with a sha that did not match its bytes. Both manifest
  files and every repo asset write now go through a sibling temp file plus `os.replace()`, the
  asset bytes land before the manifest that describes them, and regeneration stays
  write-only-on-change (an unchanged file is not even touched, so its mtime is stable).
  `update_repo_asset_manifest(check=True)` computes both documents and reports
  `drift`/`ok`/`written` without writing or creating anything; `python3 image_pipeline.py
  --check` is that call as a CI gate and exits non-zero on drift.
- **`manage_snapshots(action="restore")` mangled dotted names and swallowed partial failure
  (`P1-B2`).** Restore rebuilt every target by splitting the snapshot's dot-joined path, so a
  script whose *own name* contains a dot (`A.B`, `Part 1.5`, `UI.Shell`) was written under an
  invented parent with a truncated name — and since each write was a separate job in a bare
  loop, the first failure raised out of the tool with the place half-restored and no record of
  which half. `read_scripts` now reports `name` and `parent` alongside `path` (in
  `ArenaBridge.lua` and the mock peer), snapshots capture them, and restore writes to exactly
  those; the dot-split survives only as a fallback for snapshots taken before 6.1.0 and is
  flagged per row as `legacySplit` plus a warning that says so. Both peers' path `resolve()`
  also re-joins segments when a single segment does not match, which is what makes a dotted
  name addressable at all — a path that resolved before resolves identically. Every attempt is
  collected into `results: [{path, parent, name, ok, error, legacySplit}]` with
  `restoredCount`/`failedCount`/`notAttemptedCount`/`notAttempted`, `stopOnError` (default
  `true`) halts at the first failure instead of grinding through 200 × 30 s timeouts against a
  dead peer, and `dryRun` resolves every target and reports the plan without touching Studio
  (and is classified read-only, like `find_and_replace_scripts(dryRun=true)`).

### Developer tooling (P1-B6)
- **There is a lint gate now.** `pyproject.toml` configures `ruff` over
  `roblox-bridge/`, `jobs/` and `tools/` with `select = ["E", "F", "B", "BLE"]`, and
  `bash tools/check_lint.sh` is the single command that runs it — the same string
  locally and in CI. It exits `0` clean, `1` on a violation, `2` when ruff is not
  installed (with the two install commands printed), so a missing dev dependency is
  never silently a pass.
  - Two rules are ignored, both on purpose and both documented in the config:
    `E501` (3,994 hits — the tree embeds Luau source, dense report tables and prose
    docstrings; wrapping them changes strings the tools emit verbatim) and `BLE001`,
    the 63 blind `except Exception` handlers that P1-B6 was really about.
  - `BLE001` is **ratcheted, not forgiven**: gate 2 counts the handlers and compares
    against `tools/lint_ble_baseline.txt` (63 today). Adding one fails the build;
    removing one prints a reminder to lower the baseline so the gain sticks. That is
    the honest shape of this debt — rewriting 63 handlers in one pass is a larger
    regression risk than the handlers themselves, and a silently-ignored rule is how
    the count got to 63.
  - The 50 non-`E501`/non-`BLE001` findings were fixed rather than ignored, and one
    was a genuine latent bug: `tools/fetch_assets.py` defined `get_json()` inside a
    loop closing over that iteration's `headers` dict (`B023`) — now bound as a
    default argument. Also: 10 unused imports removed (including a dead
    `mode_from_env` re-import in `server.py`; 5 more stay and are annotated — see
    below), 4 unused-assignment findings deleted as 6 dead lines
    (`existing_agents` was fetched twice and never read, so the seeding tool now
    makes one fewer request), 15 compound `if x: y` / `a; b` lines split (each
    rewrite AST-checked against the original before being written), 3 `raise`
    statements given `from None` / `from exc` so the original cause is either
    explicitly suppressed or preserved, 4 `zip()` calls given `strict=False` to pin
    today's truncating behaviour, 6 unused loop variables `_`-prefixed, and 2
    placeholder-free f-strings de-`f`'d. `build_handoff_pdfs.py`'s five
    reportlab/pygments imports carry `# noqa: F401` — they are availability probes
    for the optional PDF toolchain, not dead code.
  - ruff is a **lint-time** dependency only: nothing in `pyproject.toml` is read at
    runtime and the stdlib-only import audit in CI still applies to every module the
    bridge loads (AGENTS.md rule 1).

### Documentation, licence and developer ergonomics (P4-D2/D3/D4/D6, P3-C3)
- **The repository has a licence (`P4-D3`).** `LICENSE` at the root, MIT, covering this
  repo's own code — the bridge, `jobs/`, `tools/` and the docs — and linked from
  `README.md` and `THIRD_PARTY_LICENSES.md`. Until now the tree shipped a third-party
  licence catalogue and no licence of its own, which contradicted the "commercial-safe"
  pitch for anyone adopting the bridge or the kit. Bundled kit assets and skills are
  unaffected: they keep their per-asset licences recorded in
  `roblox-kit/assets/registry.json` and verified by `tools/verify_licences.py`.
- **Doc counts are generated now, not typed (`P4-D2`).** `python3 -B
  tools/emit_facts.py` writes `docs/FACTS.md` from `len(TOOL_SPECS)`,
  `RESOURCES`/`RESOURCE_TEMPLATES`/`PROMPTS`, `search_skills_helper()`, the
  `roblox-kit/` directories and `registry.json`; `--check` rewrites nothing and fails
  when the committed file is stale, when the release carries more than one version
  across its nine stamps, or when a doc states a number the tree contradicts. Writing it
  found the drift the handoff predicted and more: `roblox-bridge/README.md` still
  described the plugin as **v4.1.0** in its file-role table and its `ab.ps1` example,
  listed **8** prefabs against 36, and listed 8 of 12 resources, 2 of 3 resource
  templates and 4 of 7 prompts; `AGENTS.md` claimed **20** ready-to-spawn prefabs against
  36; `OPS.md` claimed **11** resources against 12; `CONNECT.md` claimed **95** tools
  against 100. Every current-state `v6.0.0` claim in `README.md`, `AGENTS.md` and
  `roblox-bridge/README.md` is now `v6.1.0`. Dated history is deliberately left alone —
  `CONNECT.md` keeps descending release notes and only its newest one is a claim about
  today, and `OPS.md` §7 records what each v5.x release changed.
- **The docs version guard is fixed and can no longer go blind (`P3-C2.1`).** Run
  verbatim it exited 1 with `CONNECT.md: carries no version claim any more (guard is
  blind)`, because none of its three patterns matched that doc's phrasing. It now also
  scans `README.md` (which was not in the list at all), matches `ArenaBridge.lua …
  vX.Y.Z` and version-bearing headings, and falls back to every bare `X.Y.Z` in a doc
  that carries no precise claim — with lookarounds, because a naive fallback matches the
  `127.0.0` inside every loopback URL in these docs. A pattern that stops matching
  anything is itself a failure. The guard lives in `tools/emit_facts.py` now rather than
  in a YAML heredoc, so it can be run and tested locally.
- **Three test tiers instead of one (`P4-D6.3`).** `python3 -B test_bridge_mcp.py` is
  unchanged (152 tests, ~215 s, what CI runs); `--fast` runs every test but skips the two
  blocks that re-spawn this whole suite in a child process — `self_test` and
  `GET /api/self-test`, which measurement showed are ~200 s of the ~215 s — for ~71 s;
  `--unit` runs only the classes that never bind a port, 45 tests in under a second. The
  handoff asked for a sub-15 s inner loop by skipping the live-HTTP E2E classes, and
  measurement says that trade is wrong: three of those classes
  (`TestV61SecurityHardening` 31.5 s, `TestV5OpsPlatform` 22.8 s,
  `TestV55DiscoveryTunnelAndSecurity` 10.4 s) hold ~65 s of the ~71 s and are exactly the
  P0 security sweeps, so `--fast` keeps them and `--unit` is the sub-second tier. Naming
  tests now works too — `test_bridge_mcp.py TestV61SnapshotRestore` runs that class
  instead of the whole module, which removes the need for a separate loader script.
- **`arena_studio.py guide` (`P4-D6.4`).** Prints the ten commands worth knowing first
  across the 79 subcommands, with usage lines formatted by `argparse` itself and the tool
  / module / prefab counts computed from `TOOL_SPECS` and the kit directories, so the
  cheat sheet cannot drift; a renamed subcommand fails loudly instead of printing a
  command that no longer exists. It runs offline — no client, no token, no request.
- **`Makefile` (`P4-D6.2`).** `make ci` runs every gate in CI order, and each target is
  the same string CI runs: `test`, `test-fast`, `test-unit`, `lint`, `verify`,
  `docs-check`, `facts`, `luau` (now over `roblox-kit/modules` and `roblox-kit/systems`
  as well as `roblox-bridge/`, both clean), `kit`, `harness`, `secrets`.
- **`.gitignore` covers credentials wherever they land (`P4-D4`).** Runtime state and
  secrets are ignored by name, not just by directory: `tokens.json`, `audit.jsonl`,
  `fleet.json`, `fleet.json.corrupt-*`, `bus.json`, `tunnel.json`, `*.pem` and
  `SESSION.md` (deleted in this release; ignoring it stops a future session re-adding a
  tracked credentials file), plus `.venv/`, `.ruff_cache/`, `node_modules/` and the kit's
  generated artifacts (`roblox-kit/**/*.tmp` from `image_pipeline`'s atomic write, and
  `assets/images/generated/`, which holds no tracked files). The handoff's suggested
  `roblox-kit/assets/images/**/__probe*` was **not** added: nothing in the code produces
  that name — the path-confinement test writes `probe*` and cleans up after itself,
  verified by `find` after a full run.
- **A leak guard (`P3-C3`).** `bash tools/check_secrets.sh` fails if a credential or
  state file is tracked (`bridge.token`, `bridge_state/`, `tokens.json`, `audit.jsonl`,
  `fleet.json`, `bus.json`, `tunnel.json`, `SESSION.md`, any `*.pem`), if a literal that
  looks like a live owner token appears in any tracked file, or if a PEM private-key block
  does. The token rule requires 20+ characters after `arb_` because `auth_core` mints
  `arb_` + `token_urlsafe(30)` while docs and tests legitimately contain `arb_…` and
  `startswith("arb_")`; the key rule restricts the PEM label to `[A-Z0-9 ]` because the
  work order that asked for this guard is itself tracked and quotes
  `-----BEGIN … PRIVATE KEY-----` in prose, which a loose `.*` label matched. Both rules
  were negative-tested in a scratch clone: planted `bridge.token` and `tokens.json` fail
  on two rules at once, a planted `ops.pem` fails on two, and the clean tree passes. It
  guards the current tree only — a secret that was ever committed stays in history, so the
  script says to rotate (`python3 setup.py --rotate`) rather than implying a deletion
  fixed anything.

### Fixed (P3)
- **`jobs/measure_tunnel_latency.py` could report the wait window as the tunnel's latency.**
  A Studio job that outlives `--timeout` comes back HTTP 200 with `status: "queued"` and
  **no `error` field**, and the sampling loop only treated `status == "error"` as a failure —
  so the timed-out wait was appended to the samples. With no peer at all and the default
  `--timeout 60`, the tool printed `ping_studio n=1 p50 60000 ms errors 0` and exited `0`:
  a plausible-looking latency table measured from nothing, contradicting its own docstring
  promise that "a broken setup cannot produce a plausible-looking table". Now only a
  `"done"` job is a sample (matching `mcp_core._unwrap_job`, for which `"done"` is the only
  success), anything else records the status as an error, and a `no_peer`/`no_client_peer`
  reason or a no-peer message sets the documented exit `3`. Each target's peer list is also
  read up front (`GET /api/peers`, as `drill_studio_kill.py` already did), so the operator
  hears "no Studio peer … nothing to time" in about a second instead of after
  `runs × tools × --timeout`. The live no-peer test covers it.
  Two follow-ons from the same investigation: when **nothing** was measured the script now
  prints **no table** (it used to render one first and decide the exit code after, so
  `--markdown` emitted a table of `n/a` rows — the thing that gets pasted into `OPS.md` §11
  as a latency budget), and it prints up to five distinct failure reasons on stderr instead
  of only "check the URL and the bridge log" for something it already knew. The pre-flight
  is **advisory**: a target that cannot answer `/api/peers` (no such route, a token without
  read scope, unreachable host) is still measured and judged on its jobs — only an
  authoritative empty peer list short-circuits.
  - The `--transport mcp` benchmarking assertion in
    `TestV55DiscoveryTunnelAndSecurity.test_setup_token_chmod_http_mcp_config_and_operator_scripts`
    was passing for the wrong reason: that bridge has no Studio peer, so the "measurement"
    was the bridge's own refusal, timed. It now asserts exit `3` and "nothing to time", and
    benchmarking a **successful** `/mcp` call moved to the fake-bridge test in
    `TestV5OpsPlatform.test_latency_script_measures_percentiles_and_reports_auth_errors`,
    which also gained a stalled-bridge case (`status: "queued"`, one peer advertised) that
    pins exit `4` with no table.

### Test coverage (P3-T5/T6/T7)
- **18 new tests in three offline classes** (152 → 170, all inside `--unit`, so they run
  in under two seconds and bind no port): `TestV61RendererGoldens`,
  `TestV61KitIntegrity`, `TestV61OperatorScriptSmoke`. T1–T4 needed no new classes — the
  P0 sweeps already assert transport parity for every policy decision, the credential
  sweep over every route, path/URL confinement over every file-shaped argument, and
  manifest idempotency (`TestV61ManifestIntegrity`, from P1-B3).
- **The software rasteriser is now pinned (`P3-T5`).** `viewport_renderer.render_scene_png`
  had no direct test, and `rbxmx_pipeline.py` had zero references in the suite. Five fixed
  scenes — a single part, a three-part stack with labels and grid, neon/glass/force-field
  materials with transparency, a HUD overlay, and the real `spawn_plaza` + `hud_modern_shell`
  kit models — are hashed with the repo's own FNV-1a and compared against committed goldens.
  The hash is over the **decoded RGBA buffer**, not the PNG, because zlib output is not
  guaranteed stable across builds and a golden that fails only on another machine is worse
  than no golden. Also asserted: render determinism within a run, PNG magic, the
  240×160/1280×800 dimension clamps, `partsRendered`/`facesRasterized`/
  `hudElementsComposited` for every scene, and an rbxmx round trip
  (`parse_rbxmx_to_tree` → `serialize_tree_to_rbxmx` → parse) that must be a fixed point on
  six real kit models with serialization idempotent.
  - Writing it found that the **tracked** `roblox-kit/assets/screenshots/self-test-viewport.png`
    was stale: it predated the renderer's `meshPartsRendered`/`primitivePartsRendered`
    fields and 6.2% of its pixels (32,386 of 518,400) differed from a fresh render. It is
    regenerated, and `tools/build_self_test_viewport.py --check` now guards it by comparing
    decoded pixels and metadata while ignoring wall-clock fields (`renderMs`), so it can
    neither pass on a stale image nor fail on a faster machine.
- **The kit's four descriptions of itself must agree (`P3-T6`).** `registry.json` ↔ files on
  disk ↔ `asset-lock.json` ↔ `modules/Assets.lua`: every registry row is complete, unique
  and present; the type counts are the 6.1.0 kit (3,705 images / 520 models / 50 skies /
  45 audio = 4,320, with 500 GLB + 20 `.rbxmx` matching `models/` exactly); every lock row
  resolves to a registry row with equal bytes and a sha256 the registry's full digest
  extends; `Assets.lua`'s 3,800 `rbxasset://arena_assets/…` URIs are exactly the lock's and
  all resolve on disk; no asset-shaped file hides unregistered under the registry's roots
  (the only two exceptions are named in the test, so the allowlist cannot grow quietly);
  all 36 prefabs parse with their `requiredImages` present *and* registered; and a
  deterministic sample — six rows per asset type — is re-hashed against the registry, so
  the numbers are checked rather than trusted (`tools/verify_licences.py` still hashes all
  4,320 in CI).
  - The lock's two buckets prefix their `relPath`s differently (an image URI is
    `arena_assets/<relPath>`, an audio URI is `arena_assets/audio/<relPath>`); the test
    encodes that asymmetry instead of assuming one rule, because both resolve and Studio
    depends on both.
  - It found **two real kit bugs**, both fixed. `prefabs/ui_input_prompt_bar.json` required
    `kenney_inputs/keyboard_wasd.png`, which is not in the kit — and `spawn_prefab` skips
    missing images silently, so the prefab would have spawned untextured with no warning;
    its tree only ever referenced `keyboard_e`, `keyboard_shift` and `keyboard_q`, so the
    dead entry is removed and the description no longer advertises WASD and a gamepad
    button it does not contain. Four prefabs declared **`targetParent`**, a key nothing
    reads (`mcp_core` only *reports* `targetParent`; `spawn_prefab` reads `defaultParent`),
    so `ui_visual_clarity_hud` — a HUD — spawned into `Workspace` instead of `StarterGui`.
    All four are renamed to the documented key and the two prefabs that declared nothing
    now declare `Workspace`, so all 36 say where they land. Seven files, seven lines.
- **Operator scripts are smoke-tested (`P3-T7`).** `jobs/*.py` and `tools/*.py` (1,004
  lines between them) had no tests. All 11 are now checked for three properties, offline:
  `--help` works and **writes nothing** (verified by comparing `git status --porcelain`
  before and after, because two scripts did the work instead of printing help —
  `tools/build_self_test_viewport.py --help` rewrote two *tracked* kit artifacts and
  `tools/emit_facts.py --help` rewrote `docs/FACTS.md`; both now use `argparse`); nothing
  reaches the network at import time (probed in a subprocess with `socket.socket`,
  `create_connection`, `getaddrinfo`, `gethostbyname` and `urllib.request.urlopen`
  replaced by a raiser, importing via `runpy` under a non-`__main__` name so no script
  runs its real work); and a script missing an optional dependency says so without a
  traceback (`build_handoff_pdfs.py` exits 1 with "missing PDF dependency" and the pip
  command). Against a dead bridge all three jobs fail non-zero with a message rather than
  a traceback, and the existing live no-peer test now covers `measure_tunnel_latency.py`
  (exit 3, "no Studio peer … nothing to time") alongside `live_acceptance.py` and
  `drill_studio_kill.py`. The owner token in that test is built by concatenation so the
  literal never appears in a tracked file — `tools/check_secrets.sh` would otherwise fail
  on the test itself.

### Added (P5-K1 — `mechanics/checkpoint-respawn`)
- **Server-authoritative checkpoints.** The kit had 24 systems and none of them answered
  "where does this player come back?" — a genre gap for obbies, towers and any level-based
  game. `CheckpointService` discovers checkpoints by the `Checkpoint` collection tag or a
  `Workspace.Checkpoints` folder, orders them by an explicit `CheckpointOrder` attribute
  (falling back to name), and records claims per player. Touching a checkpoint claims it
  only when the toucher has a living `Humanoid`; the remote path adds a distance check
  (`CLAIM_RADIUS` 24 studs) and a 0.5 s cooldown, and is rate-limited through
  `NetGuard.allowRate(player, "CheckpointClaim", 8, 2)` — the first system in the kit to
  ship with a network guard on its own remote. **The client never tells the server what it
  has claimed**: it asks, and the server answers with state it computed itself.
- **Strict order is a config switch, not a rewrite.** `STRICT_ORDER = true` refuses
  out-of-order claims with a reason (`bad_id`, `unknown_checkpoint`, `already_claimed`,
  `out_of_order`, `cooldown`), which is what a tower wants; `false` lets any checkpoint
  claim, which is what a hub wants. Stale ids — a checkpoint renamed since the last save —
  are ignored by `highestClaimed`, `progress` and `respawnId` rather than throwing, so a
  level edit cannot corrupt a save.
- **Respawning does not hijack the game's spawns.** `DEFAULT_CHECKPOINT_ID` is `nil` by
  default, meaning a player who has claimed nothing respawns wherever the game's own
  `SpawnLocation`s put them. Once something is claimed, respawn moves `HumanoidRootPart`
  with a `RESPAWN_OFFSET_Y` of 3 so the player does not start inside the pad. `PARTY_SHARE`
  (off by default, radius 60) extends a claim to nearby players, which is what a co-op
  obby wants and what a competitive one does not.
- **Claims survive, and survive a data-service outage.** They are written to
  `data.checkpoints.claimed` through `shared.DataServiceAPI`; if that API has not appeared
  after 10 s the system warns **once** and keeps an in-memory ledger instead of erroring in
  a loop, and claims made before the profile loaded are merged in afterwards.
- **`shared/CheckpointOrder.lua` is pure and `tests/CheckpointOrder.spec.lua` covers it** —
  28 cases, 93 assertions in total across the new specs this release — including the audit
  that warns on duplicate or non-integer orders: 28 cases and 63 assertions. It is the
  first system under `roblox-kit/systems/**` to ship a spec, closing a gap the other
  systems' READMEs had promised since before 6.1.0: 17 READMEs reference a
  `tests/<name>.spec.lua`, 15 of them do not exist on disk, and three of those name a
  module that never existed anywhere in the kit (`BadgeData`, `EconomyMath`, `HatchOdds`).

### Added (P5-K2 — `ui/settings-menu`, plus reduce-motion switches)
- **A settings window the kit can actually ship.** Volume sliders (master/music/SFX, driven
  through `SoundGroup`s, the Roblox-idiomatic way), camera sensitivity
  (`UserInputService.MouseDeltaSensitivity`), invert-Y, reduce motion, on-screen hints, a
  colour-blind palette picker, rebindable actions, and a "Restore defaults" button that is
  greyed out until something genuinely differs. Every change applies immediately, so a
  player hears the volume they just set instead of guessing.
- **`SettingsConfig.SCHEMA` is one table three consumers derive from** — what the menu
  renders, what the server accepts and what a save may contain — so they cannot drift.
  `SettingsData` (pure, no Roblox types) does every conversion and returns a *reason*
  rather than silently storing garbage: `normalizeValue` refuses to coerce `"true"` or `1`
  into a toggle, checks enums against their option list, and `normalize` repairs a corrupt
  or older save by dropping unknown keys and defaulting missing ones.
- **A snapping bug found while writing the spec.** `snap` clamps to `[min, max]` and then
  snaps to `step`; when the step does not divide the range, snapping the top of the range
  lands *under* max, so a `0..1` slider with `step = 0.3` could never reach `1.0`. Snapping
  is now skipped at max. A volume control that cannot be maxed is the kind of defect no
  playtest finds.
- **The server is the authority for what is saved.** It re-normalises every incoming table,
  writes it onto the live profile at `data.settings` so `core/data` auto-saves it with its
  session lock, retries and `BindToClose` flush (a raw DataStore call would race all
  three), and replies with the *normalised* table, so a client that sent `5` for a `0..1`
  slider converges on what was stored. Saves cost one request per player per 0.5 s, plus an
  optional `NetworkGuard` endpoint (1/s, burst 4) that warns once and carries on without it.
- **A slider drag saves on release, not per move.** Applying locally per move and firing per
  move would trip that rate limit, and the limiter could drop the *final* value — leaving
  the player looking at `0.4` and stored at `0.2`. Two more client defects fixed while
  writing it: `function render()` at file scope in a `.client.lua` creates a **global**
  (now a forward-declared local), and `player:SetAttribute` from a client is a silent
  no-op, not a write, so those calls were removed rather than kept as decoration.
- **Key names are strings (`"LeftShift"`), not `Enum.KeyCode`,** and the palette values are
  plain numbers, so `SettingsConfig` and `SettingsData` stay free of Roblox types — that is
  what lets `tests/SettingsData.spec.lua` (33 cases, 93 assertions) run without a
  DataModel. `Menu`
  defaults to `F1` rather than `Escape`, because `Escape` opens Roblox's core menu, which
  this window cannot draw over: the player would press it and see nothing happen.
- **`SpringUI.ReduceMotion` / `SetReduceMotion(on)` and `StudMotion.REDUCE_MOTION` /
  `SetReduceMotion(on)`.** Both default to **off**, so a game that never installs
  `settings-menu` keeps the reference timings untouched. Suppressed: hover and press
  springs, shake, float travel, pop-ins, and the idle spin/sway/pulse effects. Deliberately
  **not** suppressed: `StudMotion.Window` open/close and `SelectTab` slides, which are the
  load-bearing part of the Stud UI feel rather than decoration. Turning reduce motion on
  also parks every idle object back at its recorded base scale before clearing the effect
  tables, so nothing is left spinning at scale 0; that required `spins[obj]` to carry
  `{ speed, base }` instead of a bare number.
- **Optional `ui/kit` integration.** With the kit installed, the window registers with
  `UIManager` (so `UIManager.open("Settings")` works, one panel shows at a time, and the
  tutorial lock is honoured instead of the menu opening over a tutorial) and a HUD tile is
  added. Without it the window still works standalone — the reason it draws its own GUI.
- **Honest about the palette.** The colour-blind options are a coarse saturation/tint aid,
  **not** a simulation of the deficiency: Roblox has no stock LUT effect, and shipping a
  fake simulation would be worse than saying so. A game with real LUTs replaces
  `PALETTE_ADJUSTMENTS` or drives its own effect from
  `SettingsAPI.onChanged("ColorBlindPalette", fn)`.

### Added (P5-K3 — `liveops/leaderboard`)
- **The ordered-store pattern the kit documented but never demonstrated.**
  `.claude/skills/roblox-lessons/references/data.md` says *"OrderedDataStore values must be
  integers; keep display metadata in a normal store; refresh on a timer"*, and `core/data`
  plus `DataStoreSafe` existed — but nothing put those together. Now a system does: one
  ordered store per board (`<STORE_PREFIX>_<board key>_<STORE_VERSION>`) holding integer
  scores keyed `Player_<UserId>`, and one plain store holding display names.
- **`DataStoreSafe.createOrderedStore(storeName, options)`** is the new half of that
  module: `Set` (throttled per key by `minWriteInterval`, with `force`), `Remove`, `GetTop`
  (plain rows rather than DataStore row objects, so no caller has to know what a page
  entry is), `GetName` (cached), `Flush`, `Pending` and `Available`. It follows the
  module's existing conventions exactly — three retries with backoff, one `warn` and an
  in-memory fallback when the cloud is unavailable, a `BindToClose` flush — and
  `createProfileStore` is untouched. Names are only rewritten when they change, so a score
  write does not cost two calls.
- **Writes are sampled, not event-driven.** Values are read every 5 s, the best seen is
  kept in memory, and one write per player per board per 30 s reaches the store — enforced
  twice, once by the service and once per key by `DataStoreSafe`. A write per currency gain
  exhausts the DataStore budget and drops the writes that matter. Two `Submit`s inside one
  interval cost one write and leave one queued, which `Status().pendingWrites` reports.
- **Degradation is a warning, never an error** — the convention this repo keeps and the one
  thing the work order singled out. Without `DataStoreSafe` the service warns once, the
  per-server board keeps working, and global requests answer with
  `warning = "missing_module"`. In Studio with API access off the first store call fails,
  `DataStoreSafe` switches to memory with a single warning, and the client shows a banner
  (`"datastore_unavailable"`). The game still runs; the board is just smaller.
- **Nothing out of a store is trusted on the way to a client.** Every row passes
  `LeaderboardMath.sanitizeRow`, which floors the score, trims the name and drops rows with
  a missing, negative or non-numeric id or score, so one hand-edited entry costs one row
  instead of the board. Names are trimmed on **codepoint** boundaries rather than by byte
  count: cutting trailing continuation bytes is not enough, because a cut landing exactly
  on a boundary would delete a character that was already complete (`"aébc"` at a 3-byte
  budget must keep `"aé"`, not fall back to `"a"`).
- **Equal scores cannot reshuffle.** Rows sort by score, then name, then id. Without the
  tie-breaks two players on the same score swap places on every refresh, which reads as a
  bug even when nothing is wrong. Board tab order is deterministic for the same reason:
  `table.sort` is not stable, so a board missing from `BOARD_ORDER` would swap with its
  neighbours between runs, and each board now carries one precomputed position.
- **Opt-out means removed, not hidden.** Ticking the box stops writes, hides the player
  from both boards, and deletes their keys from the ordered *and* name stores — a toggle
  that only stopped new writes would leave the old score up forever. It is mirrored onto
  the `LeaderboardOptOut` attribute, persisted at `data.leaderboardOptOut` when `core/data`
  is installed, honoured on join before the first sample, and it rides its own remote
  (sharing the fetch cooldown, so it cannot be used to force uncached global reads) which
  carries the view the client was looking at so a toggle does not throw the player back to
  page 1.
- **Names are resolved for the page being sent, not for the fetch.** A board is cached for
  30 s and fetched 100 deep, but name lookups happen only for the 20 rows a client is about
  to see, cached 300 s inside `DataStoreSafe` — otherwise one refresh would cost a hundred
  reads against a rate-limited store.
- **`shared/LeaderboardMath.lua` is pure and ships `tests/Leaderboard.spec.lua`** — 46
  cases, 162 assertions — covering sanitising, merging the live per-server board onto the
  cached global one (dedupe by id, higher score wins, primary wins ties so the result does
  not depend on argument order), ranking, pagination, the around-me slice, best-of and the
  write throttle's decision. `GetRank` deliberately reports a rank only within the fetched
  top 100: an exact global rank would need a scan of the whole store per query, and `nil`
  there means "outside the top 100", not "last".

### Added (P5-K4/K5 — kit modules)
- **`roblox-kit/modules/Throttle.lua`** (`--!strict`) — the two rate-limiting primitives
  the kit shares. `Throttle.new(rate, burst)` is a token bucket (refills continuously,
  allows a short burst); `Throttle.fixedWindow(limit, windowSeconds)` counts calls inside a
  window and hard-stops at the limit. They are **not** two implementations of one thing —
  they make different promises, which is exactly why both exist and both are named. Each
  returns the same four methods, so a caller can swap one for the other: `:attempt()` →
  `(allowed, retryAfter)` and never yields, `:wait()` yields until allowed and returns how
  long it waited, `:peek()` reports capacity left without consuming, `:reset()`. Both take
  an optional `{ now = fn }` clock, which is what makes them testable without sleeping.
  Documented defaults when an argument is `nil`, `0`, negative, `NaN` or infinite: rate
  `10`/s, burst `max(3, rate * 2)`, window limit `8`, window `1s` — a limiter that refuses
  everything because someone passed `0` is a worse accident than one that runs at the
  documented default, and an emergency stop is `FeatureFlags`' job.
- **`roblox-kit/modules/FeatureFlags.lua`** (`--!strict`) — stage a system without editing
  code. Flags are **attributes on `ReplicatedStorage.FeatureFlags`**, so the server writes
  one attribute and normal replication carries it to every client: no remote, no polling,
  nothing to keep in sync. `Flags.configure(defaults)` (additive, returns how many it
  applied), `Flags.get(name)` (attribute → default → `false`; never yields, never creates
  the Folder), `Flags.set(name, value)` (server-only, the only path that creates it),
  `Flags.onChanged(name, fn)` → `{ Disconnect = … }`, `Flags.all()`, and a pure
  `Flags.resolve(defaults, attributes)` so precedence is testable without a DataModel.
  Non-boolean attributes are **ignored, not coerced** — in Lua the string `"false"` is
  truthy, so an attribute set from a text field would otherwise switch a feature *on*. A
  listener registered before the Folder replicates fires once when it appears (attributes
  already set never fire `AttributeChanged`), and callbacks run in `pcall` so one throwing
  listener cannot deafen the others. The convention for a system that ships flags is a
  plain `{ FlagName = boolean }` table in `shared/FlagsConfig.lua`, required by both sides
  so the client's defaults match the server's before anything is set.
- **`NetGuard` and `NetworkGuard` refactored onto `Throttle`**, which is the point of
  extracting it: `NetworkGuard:CheckRateLimit` was a hand-rolled bucket and
  `NetGuard.allowRate` a hand-rolled window counter, and neither was reusable. Both public
  APIs are unchanged and both make the same allow/deny decisions as before (a fresh bucket
  starts full and the first `attempt` consumes one token — exactly the old
  `tokens = burst - 1` first call). `NetworkGuard.new` gained an optional `{ now = fn }`
  clock, `NetworkGuard:RetryAfter(playerKey, endpoint)` and
  `NetGuard.rateRetryAfter(player, actionKey)` are new accessors, and per-player limiter
  cleanup on `PlayerRemoving` is unchanged. **One deliberate behaviour change:** the first
  limit and window given for an `actionKey` now govern it; passing different numbers for
  the same key later used to mix the new limit with the old window's start, which half
  applied a caller bug — now it is ignored. Because the kit has no linker, both guards
  `require` their sibling `Throttle` through a `FindFirstChild` + `assert` whose message
  names the file to copy; the kit's "every module is standalone" rule now has this one
  documented exception.
- **The kit's first TestEZ specs**: `roblox-kit/modules/tests/Throttle.spec.lua` — 11 cases,
  47 `expect` calls: burst then refuse, refill timing, the burst cap however long it idles,
  a shrinking `retryAfter`, `peek`/`reset`, nonsense-input defaults, a clock that goes
  backwards, the window boundary at `start + window` rather than "a second after the last
  call", no gradual refill, a floored fractional limit, the `0` → `8` fallback, and method
  parity between the two primitives — and `FeatureFlags.spec.lua` — 14 cases, 26 `expect`
  calls: precedence, junk rejection, the `"false"`-string trap, additive `configure`,
  unknown/empty/`nil` names, `onChanged` argument checks and idempotent `Disconnect`. Both are written to need no running game —
  the clock is injected and the flag names are ones no game would use, so the specs neither
  create `ReplicatedStorage.FeatureFlags` nor mutate a place.
  - They have **not been executed**: the sandbox has `luau-analyze` (parse, type and
    undefined-global check — clean) but no Luau *runtime*, and GitHub release assets are
    not reachable from here. The arithmetic was verified instead by transliterating
    `Throttle.lua` and `FeatureFlags.resolve`/`configure`/`get` line by line into Python
    and replaying **71 of their expectations** (57 for `Throttle`, 14 for `FeatureFlags`;
    all reproduced — the transliteration checks the arithmetic the specs depend on, not
    every `expect` line, since some assert Lua types rather than numbers).
    Running them for real needs Studio, which is what P5-M1's `run_testez_suite` is for.
- **`tools/check_globals.sh` learned TestEZ's injected globals** (`describe`, `it`, `xit`,
  `fit`, `expect`, `beforeEach`/`afterEach`/`beforeAll`/`afterAll`). `CONVENTIONS.md`
  already required `tests/*.spec.lua` for pure modules, so the `make luau` scan would have
  reported every clean spec in the kit as full of undefined globals — a guard that rejects
  the convention it is supposed to protect.
- **`roblox-kit/modules/README.md`** (new): what the module layer is, the copy rule and its
  one v6.1.0 exception, an index of all **35** modules with each one's strictness mode and
  a line describing it, the rate-limiting consolidation with the before/after semantics,
  the feature-flag rules, how to run the specs, and a checklist for adding a module.
  `tools/emit_facts.py --check` gained **gate 5**: every `modules/*.lua` must appear in that
  index, so a new module cannot ship undocumented. Proved by planting
  `ZzUnindexedProbe.lua` (`no index row for modules/ZzUnindexedProbe.lua`, exit 1) and
  removing it.
- Module count 33 → **35** in `README.md` (both places), `CONNECT.md`, the generated
  `docs/FACTS.md` and the P3-T6 golden in `test_bridge_mcp.py` (whose message now says what
  the 33 was).
- **A race in the P3-T7 `--help` oracle, found by running the gates.** That test proved
  "`--help` writes nothing" by diffing a repo-wide `git status --porcelain` before and after
  — but `self_test` runs a *second concurrent copy* of the whole suite as a subprocess, and
  that copy's tests legitimately rewrite `roblox-kit/assets/asset-lock.json`,
  `modules/Assets.lua` and the generated images. So the outer copy blamed the inner copy's
  writes on `--help` and failed an otherwise clean run (one failure in `make ci`, gone on
  the next run — the signature of a race, not of a regression). The oracle is now scoped to
  the paths these eleven scripts actually own (`docs/FACTS.md`, `assets/registry.json`, the
  two `screenshots/self-test-viewport.*` artifacts, and the file lists of `docs/`,
  `handoff/`, `assets/screenshots/` and `assets/images/arena_skies/`), hashed by content,
  plus a second cheap oracle: help output must not start a line with `wrote`/`written`/
  `regenerated`. Both were proved to fire by sabotaging `emit_facts.py --help` twice — once
  to append to `docs/FACTS.md` silently (caught by the hash diff) and once to print
  `wrote docs/FACTS.md (21 facts)` before argparse ran (caught by the announcement check) —
  then restoring the file byte-identically (`md5sum -c`).

### Added (P5-M1 — three MCP tools: kit integrity, asset references, TestEZ)
- **`audit_kit_integrity`** (`readOnlyHint: true`) — the P3-T6 kit cross-check behind an
  agent-facing tool, built as **one function with two callers**: `audit_kit_integrity_report`
  is what the tool runs *and* what `TestV61KitIntegrityAuditTool` asserts against, so an
  agent asking "is the kit intact?" and `make ci` asking it cannot drift apart. It compares
  all four self-descriptions of the kit — `assets/registry.json`, the files on disk,
  `assets/asset-lock.json`, `modules/Assets.lua` — plus the manifest leg, and reports
  `missingFromDisk`, `unregisteredOnDisk`, `rowProblems`, `lockDrift`, `assetsLuaDrift`,
  `manifestDrift`, `hashMismatches` and `checked`, each as a clipped list beside an
  unclipped `*Total` so a short list never reads as "few findings". `ok` is false when any
  total is non-zero, when `errors` is non-empty, or when the manifest leg did not run
  *without* saying why: for a `kitRoot` other than the repository's own kit the manifest
  check is skipped and reported as skipped, because that check always reads the real repo
  and quietly answering for another directory would be a lie. `verifyHashes` samples four
  rows per `assetType` (first, last, third, two-thirds) rather than a fixed stride over the
  registry — a stride can skip a small category entirely and report a clean kit. `kitRoot`
  goes through `safe_local_path`, so `/etc`, `~`, `../../etc` and `roblox-kit/../../..` are
  refused instead of read and quoted back.
- **`audit_asset_references`** (`readOnlyHint: true`, live peer *or* a supplied tree) —
  catches the classic "the image was deleted from the kit but the place still points at it".
  Scans instance `properties`, `structuredProperties`, `attributes` and script sources for
  `rbxasset://arena_assets/…` and `rbxassetid://…`, and reports `missingKitAssets`,
  `unresolvedKitFiles`, `unknownCloudIds`, `duplicateReferences`, `conflictingIds`,
  `cloudIds` and `commentedReferences` — every finding carrying `where` (a list of
  `Path.Property` or `Path:line`) and `references`, because "this asset is missing" without
  its locations leaves an agent grepping. Works offline from `{tree, scripts}` so the whole
  report is replayable in a test, and live by `inspect` → `hash_scripts` → batched
  `read_scripts` with `depth`, `maxChildren` and `maxScripts` bounding the payload; the
  report says which path ran. Three details that were wrong once and are now tested: kit
  asset paths legitimately contain spaces (`kenney_fetched/2d/Flag Pack/AD.png`), so
  extraction is context-aware — a *string* property value is the whole URI, a serialised or
  script value is matched quoted, and only free text falls back to whitespace delimiting;
  a reference behind a `--` comment is tagged `comment: true` and listed but never counted
  as a finding; and two line-tagged hits are two references, not one, so a script that
  requires the same asset on three lines reports a count of three places to fix.
  **The kit publishes no Roblox cloud ids** — all 3,800 `asset-lock.json` entries carry
  `cloudUri: null`, and `registry.json`'s `sourceId` is fetch provenance, not an asset id —
  so `rbxassetid://` references are listed but *not* judged: the report carries
  `manifestTracksCloudIds: false` and a `note` saying so rather than inventing thousands of
  false positives.
- **`run_testez_suite`** (`readOnlyHint: false`, **confirm-gated**) — the kit ships
  TestEZ-style `tests/*.spec.lua` and nothing ran them. This composes primitives that
  already exist instead of adding a Studio capability: build a scratch container
  (`ServerStorage.ArenaTestSuites` by default) holding one ModuleScript per spec plus a
  runner, hand the runner to `run_studio_tests` — the `StudioTestService` path, so the
  session is reported and its injected runner torn down by that machinery — then delete the
  container, whether the suite passed, failed or threw. The place is left exactly as it was
  found unless `keepContainer` is set (for follow-up `execute_luau`), and the report says
  what it installed, what it removed, and `maxSpecs` as applied. `maxSpecs` clamps toward
  the *stricter* bound: `0` means 1, never the 50-spec default, and the cap slices the list
  before batching so it bounds how many scripts are read rather than just how many batches
  run.
- **`roblox-bridge/testez_runner.py`** — the Luau that gets installed, and the reason the
  tool can be honest about what ran. TestEZ is nowhere in this repository, so the runner
  looks for the place's own copy first (`testezPath`, then a `TestEZ` ModuleScript under
  `ReplicatedStorage`/`ServerStorage`, then `Packages/TestEZ`) and otherwise falls back to a
  bundled shim covering the subset the kit actually uses: `describe`/`it`/`itFOCUS`/`itSKIP`/
  `fit`/`expect`/`beforeEach`/`afterEach`/`FOCUS`/`SKIP` with `equal`, `ok()`, `truthy()`,
  `near(expected, tolerance)`, `greater`, `less`, `throw([message])` and a `never` chain.
  `runner` in the report always names which one ran — **a green run under the shim is not a
  green run under TestEZ** and the report refuses to let the two be confused.
  `scan_spec_dsl` cross-checks a spec's source against `SUPPORTED_DSL`/`SUPPORTED_MATCHERS`
  and the tool reports `shimGaps`: a spec using a construct the shim lacks would otherwise
  have its assertions skipped and still report green. That gate found a real gap while being
  written — `modules/tests/FeatureFlags.spec.lua` asserts with `.to.throw()`, which the shim
  did not implement — and all five specs in the repository are now covered.
- **`roblox-bridge/asset_reference_audit.py`** — the pure half of `audit_asset_references`
  (`load_kit_manifest`, `collect_references`, `audit_asset_reference_report`), following the
  `scene_auditor.py` + `audit_3d_scene` precedent: live fetch in the helper, judgement in a
  module that takes plain data, so the logic is testable without a peer.
- **Neither audit is in `INSPECTOR_MIXED_TOOLS`, and that is deliberate.** That set exists
  for tools annotated as writers that nevertheless have read-only *modes*, which a read-only
  Inspector token may use. The two audits are annotated `readOnlyHint: true` and are visible
  without it; `run_testez_suite` has no read-only mode at all, so listing it would hand a
  read-only token a write. `test_a_read_only_inspector_token_sees_the_audits_and_not_the_suite_runner`
  asserts both halves.
- **What CI proves and what it does not.** 33 tests cover the report functions against the
  real kit (4,320 registry rows, 3,800 lock entries, 3,800 `Assets.lua` URIs, 16 sampled
  hashes), 17 sabotage mutations of a synthetic four-asset kit each asserted against the
  counter it must move, the offline and live reference paths against the mock peer, the
  install/run/cleanup plumbing, every refusal, and the runner source through the
  repository's own `luau-compile`/`luau-analyze` (syntax clean, zero undefined globals,
  zero unused locals). **Nothing here executes Luau**, so per-spec results under
  `run_testez_suite` — and any use of these tools against a live place — remain
  operator-verify.

### Added (P5-M2 — two MCP resources, and the posture report behind one of them)
- **`mcp://bridge/policy`** — the *effective* security posture, and the resource an operator
  should read before exposing a bridge. `authMode`, gate mode, the tool set the gate
  actually covers, token counts by role, the bound address, tunnel state, the request body
  cap and the CORS allowlist, plus a computed `risks` list (`{id, severity, message, fix}`,
  worst first, every entry naming a real flag), one `exposed` boolean, and a `riskLevel`
  that answers "must the operator act now?" rather than "is anything worth reading" — so
  `review` and `info` items are listed without owning the headline, because a level that can
  never read `ok` trains everyone to ignore it. P0-S5 made an open bridge on a public bind
  loud at *startup*; this makes it readable at any time, which is the difference between a
  warning that scrolls past and one an operator can go and look at.
- **One function, three surfaces.** `BridgeState.policy_report()` is read by
  `mcp://bridge/policy`, `GET /api/policy` (read scope — anonymous gets 401, and
  `/api/health` stays the minimal public probe) and `bridge_ops {"action": "policy"}`, which
  is classified as a read so it stays ungated. They cannot disagree, which was the
  requirement: a dashboard that computes its own posture is a second opinion.
- **No secret material, and no prefix of any.** `/api/policy` is read-scope while
  `/api/tokens` (which does show prefixes) is admin-only, and `TokenRecord.prefix` is
  `raw[:8]` — the first eight characters of the real secret. So the report aggregates tokens
  by role and exposes no per-token rows at all; `test_tokens_are_counted_by_role_and_never_quoted`
  asserts neither a value nor a prefix appears anywhere in the JSON.
- **Two findings this resource exists to surface, both invisible before it.**
  `gate_mode_unrecognised` (critical): `--require-confirm` accepts `off | destructive | write
  | all` and silently falls back to `off` for anything else, so `--require-confirm=always`
  leaves the bridge ungated while the operator believes a human is in the loop — the report
  compares the requested mode with the one in force. And `destructive_not_gated`, computed
  live from `destructiveHint` annotations against `CONFIRM_GATED_TOOLS`, which found
  **`require_fresh` outside the curated set**: annotated destructive, described as running a
  probe whose "module initialization and probe code can have side effects outside the clone
  … may need confirmation", gated in `write` and `all` modes but not in `destructive`, which
  keys on that list. It is the same bug class P0-S1 closed for `run_luau`/`execute_luau`/
  `probe`, and it is now gated too; the existing destructive-mode test covers it.
- **`mcp://kit/integrity`** — the P5-M1 kit cross-check as a pollable resource: the same
  `audit_kit_integrity_report()` the tool and CI use, cached 30 s because it re-reads 4,320
  registry rows, 3,800 lock entries and all of `modules/Assets.lua` (~0.7 s). The payload
  carries `cacheAgeSeconds`, `cacheSeconds` and `cached`, because a cached answer that does
  not admit it is a stale report wearing a fresh timestamp. The computation happens outside
  the cache lock: holding it for 0.7 s would serialise every concurrent reader behind one
  filesystem walk, and the worst case of two overlapping misses is a duplicate computation,
  not a wrong answer.
- **19 new tests, 222 total**: the risk matrix offline (open auth, public bind, tunnel
  published without auth, wildcard CORS, read-only mode, four unrecognised gate modes,
  revoked tokens, worst-first ordering, every risk carrying a fix), and the transport claims
  live (401 anonymous / 200 read-scoped, all three surfaces returning the same document, the
  cache hitting and expiring, `resources/list` at 14 with both new URIs reachable through the
  cursor).

### Added (P5-M3 — three MCP prompts that render live state and degrade without lying)
- **`security_review`** — walks the P0-S1..S6 checklist against the *running* bridge and
  renders `BridgeState.policy_report()` into the prompt as it is fetched: `riskLevel`,
  `exposed`, auth mode and token population by role, the gate mode in force and how many
  tools it covers, `destructiveNotGated`, the bound socket, the tunnel, the body cap and the
  CORS allowlist, then every risk worst-first with its fix. It sends the agent to the three
  evidence sources the handoff names (`mcp://bridge/policy`, `/api/audit?verify=1`,
  `/api/tokens`), gives each P0 item a concrete check whose *refusal* is the pass condition,
  and states the ground rule that matters more than the checklist: **every claim cites the
  call that produced it, and anything unchecked comes back as `unverified` with the exact
  command an operator must run**. It also forbids pasting a token value, hash or prefix into
  the report, and says out loud that it is read-only by intent and must not drift into a
  remediation run.
- **`kit_integrity_triage`** — renders the live `audit_kit_integrity` counters (offline, so
  it works with no bridge and no Studio at all) and orders the repairs so that none of them
  can make things worse. It carries the four rules this repository learned the hard way:
  `modules/Assets.lua` is generated by `image_pipeline.py` and must be regenerated, never
  hand-edited; a kit JSON must never be re-serialised with `json.dumps`, because the
  committed files keep short arrays inline and a default dump explodes them across thousands
  of lines; a `tools/verify_licences.py` failure means a file **moved**, not that the fetcher
  is broken; and `git checkout --` is the whole repair when the drift is uncommitted churn.
  Every finding class gets its own repair — including the one that must not happen, deleting
  a registry row to silence a `missingFromDisk` error, which is how an asset quietly leaves
  the licence registry. It also warns that `hashMismatches: 0` with `verifyHashes` off means
  nothing was hashed, not that nothing is wrong.
- **`testez_first_workflow`** — the spec-first loop for a kit system: write
  `tests/Xxx.spec.lua` against a pure `shared/XxxMath.lua` so it can run without a
  DataModel, static-check with `luau_check` and `tools/check_globals.sh` (noting that
  `luau-analyze` reports `game`/`Instance`/`warn`/`task` as baseline noise on kit Lua),
  *then* write the feature, then execute with `run_testez_suite` — and read `runner` and
  `shimGaps` before believing a green result, because `bundled-shim` is not TestEZ's verdict.
  It names TestEZ's `to.equal` trap (reference equality on tables, so comparing against a
  literal asserts nothing) and closes with the limits in order of strength: what is proved
  here (parses, types, no undefined globals, pure arithmetic replayable outside Studio) and
  what is **not** (any spec passing under TestEZ in Studio, anything needing a DataModel,
  replication, `task.wait`, players or DataStore — those are operator-verify, with the exact
  call to hand over).
- **Degradation is a statement, not a blank.** `POLICY_FALLBACK`, `KIT_INTEGRITY_FALLBACK`
  and `PEER_FALLBACK` follow `BUS_FALLBACK`'s contract: a prompt that cannot read live state
  says so in the text it hands the agent. An absent measurement must never look like a clean
  one — an empty posture section reads as "nothing wrong here", which is the opposite of the
  truth. All three renderers never raise, so a dead bridge degrades a prompt instead of
  failing `prompts/get`.
- **14 new tests, 236 total**, and one stale golden retired rather than re-typed: the prompt
  test asserted `len(PROMPTS) == 7`, a literal that goes stale every time a prompt lands. It
  now asserts the invariant that actually matters — **every advertised prompt renders**, with
  its description matching its `PROMPTS` entry — so a prompt registered without a branch in
  `get_mcp_prompt` (which would raise `KeyError` the moment a client asked for it) fails
  immediately, and adding one does not. The rest cover the checklist content, argument
  substitution, offline rendering of the real kit numbers, live rendering of the posture and
  the attached peer, and degradation against a dead bridge.

### Added (P5-SK1/SK2 — two skills, written against this repository's code)
- **`.claude/skills/roblox-observability-and-telemetry/`** (+ `references/logging-patterns.md`,
  `references/budgets-and-sampling.md`) — client and server logging discipline, FPS and memory
  budget checks, crash detection, and what Studio's output window can and cannot tell you. The
  organising idea is that observability here has **two halves** which a confusing report usually
  conflates: Studio-side (`get_console_output`'s `level`/`source`/`search`/`sinceIndex`/`dm`
  filters, and `get_studio_state`'s `memoryMb` from `Stats:GetTotalMemoryUsageMb()` and
  `physicsFps` from `workspace:GetRealPhysicsFPS()`) and bridge-side (`/api/metrics`,
  `studio://jobs`, `/api/events`, `/api/audit?verify=1`). A tool call that "took 12 seconds" is
  either a slow script or a job queued behind a paused queue, and only both halves together say
  which.
  - **`nil` is not `0`.** Both samples are `pcall`-guarded in the plugin and come back `nil`
    when the read failed, so reporting "0 FPS" from an absent field is a false negative exactly
    where a budget check is supposed to catch one. The neighbouring `dm`/`isEdit`/`isRunning`/
    `playtestActive` fields decide whether a number is a measurement at all.
  - **Crash reporting is inference, and the skill says so.** The process that would have logged
    a crash is the one that died, so the only signal is bridge-side: an orphaned job, the
    reaper's ~30 s grace, `peer_crash_loop`, `job.crash_loop`, `bridge_jobs_crash_loop_total`,
    and `bridge_peers_online` falling to 0. A crash inside your own `execute_luau` probe is
    self-inflicted and must be declared as such, because the counter cannot tell the difference.
  - **What `perf_audit` will not tell you**, from its implementation rather than its
    description: `triangleCount` and `textureMemoryEstimateMB` are always `null` (its own
    `warnings` field says the plugin does not expose that metadata), `uniqueMeshCount` counts
    `MeshPart` *instances* rather than distinct meshes, `mobileVerdict` is a threshold over a
    walk bounded by `depth: 20` and `maxChildren: 500` — so a `low` verdict on a deep or wide
    place can be an artifact of the child cap — and it reads the **edit** DataModel, i.e. the
    authored place rather than what a streaming client holds.
- **`.claude/skills/roblox-save-migration/`** (+ `references/migration-steps.md`,
  `references/datastoresafe-gaps.md`) — DataStore schema versioning, migration-step guarantees
  and rollback, built on the kit's real engine in `systems/core/data` (`DataConfig`,
  `DataTemplate`, `DataMigrations`, `SaveMigrations`, `DataService`, vendored `ProfileStore`).
  Pairs with `roblox-data-reliability`, which covers persistence broadly and only mentions
  migration; this is the deep end on versioning.
  - **The central lesson is the kit's own comment:** *migrate before Reconcile, which would
    fill a missing `dataVersion` from the template*. Reconcile first and the engine sees
    `version == targetVersion`, returns `current`, and no step ever runs — every old save reads
    as migrated while still holding the old shape.
  - All six statuses documented against the engine that returns them (`current`, `migrated`,
    `reset`, `newer`, `missingStep`, `failed`), with the guarantee that a refusal ends the
    session **with the save untouched**; steps keyed by the version migrated *from*; the version
    stamped after each successful step so a step never stamps itself; and `pcall` around each
    step, which is why a step must not raise to signal a special row.
  - **Rollback is the `newer` status, not a down-migration** — there is none here by design —
    which makes writing the refusal path part of shipping a migration rather than part of
    undoing it. `DataService` deliberately does *not* warn on `newer` while it does on
    `missingStep`/`failed`, because during a staged rollback `newer` is expected traffic; a log
    that treats it as an error trains everyone to ignore the two statuses that are real.
  - **Studio never touches production:** the store gains `DataConfig.STUDIO_SUFFIX`, so a
    playtest proves `PlayerData_Studio`, and with API access off ProfileStore falls back to
    memory by itself. A migration "verified" that way never met a DataStore, and the skill
    requires saying which of the two you had.
  - `references/datastoresafe-gaps.md` covers the kit's *other* persistence module, which has no
    migration hook at all, and three behaviours that silently defeat one: `reconcile` iterates
    the template so it stamps a `dataVersion` before `Get` can return the row; `Save()` **returns
    `true` after three failed cloud writes** (the retry loop falls through to `return true`), so
    its return value is not evidence of persistence; and the memory copy is written *before* the
    cloud attempt, so after a failed save `Get` shows the new data while the store still holds
    the old row and the next session migrates it again. That is why idempotence is mandatory
    here rather than tidy. In Studio the first failed `GetAsync` also latches `cloudAvailable`
    false for the rest of the process.
- **A gap stated rather than glossed:** `systems/core/data/README.md` promises
  `tests/SaveMigrations.spec.lua` and says it fails until every version from
  `MIGRATION_BASELINE` to `DATA_VERSION - 1` has a step, but the system ships **no `tests/`
  directory**, so that guard does not run today. The skill says so, and
  `references/migration-steps.md` supplies the spec to write — including the note that
  `run_testez_suite` copies only `*.spec.lua` plus a runner into its scratch container, so a
  spec resolving its subject via `script.Parent.Parent` needs the modules installed in the
  place's ReplicatedStorage, and the two-branch `findShared` helper the other kit specs use is
  what makes a spec work in both layouts.

### Fixed (P5-SK1/SK2 — a frontmatter name nothing parsed)
- `.claude/skills/roblox-stud-ui-design/SKILL.md` declared `name: stud-ui-clean-roblox`. Nothing
  reads that field — `_skill_files()` keys skills by directory — so `search_skills` and
  `apply_skill` were unaffected, and the mismatch was invisible to every existing test. An agent
  that read the frontmatter and trusted it would have called `apply_skill("stud-ui-clean-roblox")`
  and got `KeyError: Skill not found`. Corrected to match the directory, and the invariant
  (frontmatter `name` == directory == the identifier the tools use) is now asserted for all 35
  skills rather than assumed.

### Test coverage (P5-SK1/SK2)
- `TestV61NewSkills` (8 tests, 244 total) covers pack-wide frontmatter shape, the
  `## Verification` requirement, topic discovery for both new skills, and the reference files
  (listed, readable, and findable by reference search with `referenceSearch.complete` true).
- Two tests tie each factual claim to the source that makes it true, so stale prose fails a
  test instead of misleading an agent: the observability skill's claims against
  `ArenaBridge.lua` (`GetTotalMemoryUsageMb`, `GetRealPhysicsFPS`, `memoryMb = okMem`),
  `mcp_core.py` (`"triangleCount": None`, `"maxChildren": 500`) and `server.py`
  (`peer_crash_loop`, `job.crash_loop`, `bridge_jobs_crash_loop_total`); the migration skill's
  against `SaveMigrations.lua` (the six statuses, extracted with a regex so a renamed status
  fails), `DataService.server.lua` (the migrate-before-Reconcile comment, the `~= "newer"` warn
  guard), `DataConfig.lua` (`STUDIO_SUFFIX = "_Studio"`) and the README. Every tool either skill
  names is asserted to be a registered `TOOL_SPECS` entry, and `run_luau` is asserted *not* to
  be one — it is a job kind, verified through `policy_report()["confirmGate"]["gatedJobKinds"]`.
- Adding a skill changes every IDF in the search index, so the pack's documented top hits are
  re-asserted rather than assumed: "failed datastore load" and "persistence" still resolve to
  `roblox-data-reliability`, "performance profiling" to `roblox-performance-profiling`,
  "receipts and duplicate purchase rewards" to `roblox-monetization`. New: "telemetry",
  "observability", "logging", "crash reporting" and "memory budget on mobile" resolve to
  `roblox-observability-and-telemetry`; "migration", "schema version" and every natural
  save-format phrasing resolve to `roblox-save-migration` with `roblox-data-reliability`
  consistently second, so the pairing is visible instead of one skill hiding the other.
- **Historical note from the v6.1.0 handoff, superseded by the Unreleased pack-wide update above:**
  at that point `## Verification` was not universal — 14 of 35 skills had one, and the test was
  scoped to selected skills. The remaining 21 were considered out of scope then; they now have
  tailored sections, and the test enforces the requirement across all 35.

### Added (P5-U1/U2/U3 — the Ops tab shows what is exposed, hands out the right URL, and answers to a keyboard)

- **U1 — a Security Posture panel, first card in the Ops tab.** It renders `GET /api/policy`,
  the same `BridgeState.policy_report()` behind `mcp://bridge/policy` and
  `bridge_ops {"action":"policy"}` (P5-M2), so the console cannot disagree with the resource an
  agent reads. Six cards (auth mode, gate mode + gated tool count, bound `host:port` with
  `PUBLIC`/`loopback`, tunnel state and URL, CORS wildcard-or-allowlist, token counts by state),
  a `riskLevel` + `exposed` pill, and one row per finding in severity colour with the report's
  own `fix` string. The banner is deliberately **narrower** than the risk list — it fires only on
  `auth.mode == "open"` or `confirmGate.mode == "off"`, the two configurations that let a stranger
  drive Studio or let an agent delete something nobody asked about; a panel that shouted at every
  finding would be ignored by week two. `risks` and `fix` come from the server and are rendered
  through `esc()`, so a message can describe an attack without becoming one. The report carries
  counts only — never a token value, never a prefix — so **Copy report** is safe to paste.
  Refreshes with the Ops tab every 4 s, on `r`, and on its own button.
  - **A failed read clears the panel instead of keeping the last numbers.** `policyUnavailable()`
    sets every card to `unknown`, the pill to `not measured`, prints the reason, and nulls the
    cached report: a green posture that no longer describes the bridge is worse than no posture.
    Malformed JSON degrades the same way as a 401. This matters because `/api/policy` is
    read-scope — a dashboard opened through the tunnel or a LAN address cannot authenticate
    itself (`/api/local-boot` withholds the token off loopback), so the panel is unreachable
    exactly in the case where an operator is most likely to be looking at it.
  - The panel reads the route; it does not recompute the verdict in JS. Two regex assertions in
    `TestV61DashboardU1U3` forbid assigning `riskLevel`/`exposed` (outside `report.…`) and forbid
    reading `health.authMode`, so a second, drifting opinion of "are we exposed?" cannot appear.
- **U2 — one config per transport, and the tunnel one stops guessing.** The single
  "Local or Tunnel" snippet built from `tunnel-url input || window.location.origin` is now three:
  **stdio** (`python <mcp_server.py> --auto-install-plugin` + `BRIDGE_URL`, for Claude Code /
  Cursor / Claude Desktop), **HTTP local** (`type: "http"` against the origin this page was served
  from), and **HTTP tunnel** (the live tunnel URL from `/api/ops`, trailing slash stripped).
  `copyMcpConfig(transport)` backs all three buttons; `copyMcpConfig(null)` behaves as `tunnel`
  because that is what the old button did.
  - **A real bug, found by the new test rather than by inspection:** `renderPrompts()` computed
    its handoff prompt's `pubUrl` the same way, so the *"Direct Tunnel / Streamable HTTP MCP"*
    prompt — the text an operator copies to tell a **remote** agent how to reach this bridge —
    could say `Base URL: http://127.0.0.1:8077`. That URL is not wrong from the operator's
    machine, which is why nobody noticed; it is wrong for every recipient. The prompt and the card
    now prefer the live `publicUrl`, then the typed URL, then refuse: `<NO_TUNNEL_URL — start it in
    the Ops tab>`, with the tunnel card explaining why it will not fall back and the copy button
    toasting instead of copying a plausible-looking localhost address.
- **U3 — keyboard shortcuts.** `/` focuses a search field (the two filters live in the Studio Kit
  tab, so elsewhere it says so and jumps there rather than focusing something unrelated), `r`
  re-reads jobs/ops/policy/fleet/bus, `g` then `o` opens the Ops tab (1.2 s chord). All three are
  inert while typing in `INPUT`/`TEXTAREA`/`SELECT`/`contentEditable`, inert with Ctrl/Meta/Alt
  held — Ctrl+R stays the browser's reload — and inert on `defaultPrevented`. They are listed in
  the Tips tab, so they are discoverable from the page that has them.
- **Narrow-viewport pass (390×844).** A `@media (max-width: 430px)` block stacks the Ops/fleet
  control rows, makes form controls fluid and collapses risk rows to one column. The cause is
  fixed rather than hidden: `html,body{overflow-x:hidden}` was already in the stylesheet, and
  clipping an overflowing control means it is *unreachable*, not that the layout is fine — the
  new block neutralises the inline `width:`/`min-width:` values in the markup that forced the
  overflow (largest inline width in the page is 366 px, so 430 px holds). Every icon-only button
  (camera orbit, chat refresh) gained an `aria-label`; decorative glyphs inside labelled buttons
  are `aria-hidden`.

### Test coverage (P5-U1/U2/U3)
- `node roblox-bridge/tools/dashboard_harness.js` grows from 8 to **14 checks**, loading the real
  `static/dashboard.js` into a stub DOM: banner conditions (open auth, off gate — and *not* for a
  public bind that is scoped and gated, which is a risk row rather than a banner), pill class and
  suffix, hostile `message`/`fix` rendering inert, `policyUnavailable` clearing every field,
  malformed payload degrading identically, the three transport configs and the tunnel refusal, and
  shortcut guarding. `POLICY_REPORT_KEYS` is asserted equal to `sorted(BridgeState.policy_report())`
  so a new report field breaks the harness on purpose.
- `TestV61DashboardU1U3` (9 tests) asserts the markup and CSS as data — panel present in the served
  document, `data-act` sites resolving, every glyph-only button labelled, the two regexes above, and
  the media query's contents — because no browser runs in CI. `TestV5OpsPlatform`'s
  dashboard-token test now also pins the panel's presence *and* the 401 that makes its
  `UNAVAILABLE` state reachable.
- 253 tests, ~250 s. Nothing here spends network time: the new tests read files and one stub DOM.

### Documentation (release mechanics — README security posture, OPS.md §14)

- **`README.md` gained a `## Security posture` section**, which is the thing a new user needs
  most and which until now existed only as scattered prose: the shipped defaults in a table
  (bind `127.0.0.1`, auth `scoped` because a first run *generates* `bridge.token` at `0600`,
  gate `off`, 32 MiB body cap, no credentials in URLs except the two plugin routes) each with
  the flag or env var that changes it; the three roles and why an agent should get a scoped
  token rather than the owner credential; the three properties the code depends on
  (`enqueue_job()` as the single gate chokepoint, `is_tool_call_read_only()` as the only
  read oracle, the three `safe_*` path/URL helpers); the dashboard's response headers; and a
  pointer to the six findings. It states the defaults and tells you to read the *effective*
  ones from `/api/policy`, because prose goes stale and a running bridge does not.
- **`docs/OPS.md` gained §14 "Security model and review history"** so the next audit starts
  from evidence rather than repeating this one: §14.1 the model in one page (roles, gate modes,
  defaults, the three invariants), §14.2 each of P0-S1..S6 written as *what you could do →
  what changed → the test names that fail if it regresses*, including the secondary holes
  behind each headline finding (S1's caller-written `elicitation_capable` and body-supplied
  `gateCleared`; S4's six further unconfined sinks found by sweeping all 100 schemas),
  §14.3 four commands to re-audit a running bridge, and §14.4 what none of it proves — no
  live Studio, no live tunnel, no TestEZ inside Studio, no real DataStore, with pointers to
  §10.1..§10.4 where those commands live.
- **P5-X1 (`bridge_ops` write actions for the kit) was skipped, deliberately.** The handoff
  offers "skip if P5-M1 is enough", and the write half is the part that should not exist:
  `kit_sync_manifest` would rewrite `roblox-kit/assets/asset-lock.json` (3,800 rows) and
  `roblox-kit/modules/Assets.lua` from a remote agent over a public tunnel, and the repair it
  performs is a *git* operation — regenerate in a working tree, read the diff, commit. An
  agent that can rewrite the kit manifest remotely can make 4,320 hash-verified assets look
  verified without anyone seeing the change, which is the one capability the licence registry
  exists to prevent. Detection is already agent-facing and offline-testable
  (`audit_kit_integrity`, `mcp://bridge/kit-integrity`, the `kit_integrity_triage` prompt);
  repair stays with `python3 roblox-bridge/image_pipeline.py` and a human reading
  `git diff`. `bridge_ops action=kit_integrity` as a *read* alias was also skipped — it would
  be a second name for a tool that already exists, and §14.1's second invariant is that there
  is one oracle per question.

### Removed (P2 — NightLoop)
- **`nightloop/` is gone**, with its in-repo copies and every reference: 125
  tracked files, −37,441 lines. That is the reference horror-survival experience
  (8 entities + 6 night modifiers), its static Luau analysis workbench
  (`nightloop/tools/audit.sh`; the equivalent check that stays is
  `bash roblox-bridge/tools/check_globals.sh <dir>`), the `roblox-bridge/nightloop/`
  export mirror, `roblox-bridge/patches/` (four Place1 patch scripts plus their
  `ORIGINAL_*` backups), and the twelve NightLoop-specific operator jobs in `jobs/`
  (`baseline_survey`, `climb_check`, `drift_audit`, `hash_diagnostic`,
  `night_watch`, `preview_climb`, `push_climb`, `set_config_flag`,
  `set_whisperer_ids`, `whisperer_check`, `make_push.py`,
  `repo_hashes_2026-10-07.txt`). The three general drills stay:
  `jobs/{live_acceptance,drill_studio_kill,measure_tunnel_latency}.py`.
  `roblox-bridge/tools/{render_posesheet.py,capture_poses.lua}` went with it — the
  NightLoop monster rig was their only subject.
  - 12,985 lines of that Python were a *third* divergent copy of the bridge
    (v3.4.0 against 6.1.0), which is the reason to delete rather than archive:
    three copies of `server.py` are three places to miss a security fix — the P0
    work in this same release would otherwise have had to be applied twice more.
    `roblox-bridge/` is now the only bridge.
  - Kit content is untouched: `roblox-kit/systems/mechanics/horror-director/`, the
    `horror_*` prefabs and `ui_horror_sanity_vitals_hud.json` are kit material, not
    NightLoop. The horror showcase still renders — it was always hardcoded geometry
    plus those kit prefabs, never a read of that tree — under its new canonical key
    `showcase:horror_cabin`, labelled "Horror Cabin, FuseBox, SafeRoom &
    Generator"; `showcase:horror_nightloop` stays as a deprecated alias so a saved
    command keeps working.
  - References were repointed, not just deleted: the Luau tool-binary search path
    lost `nightloop/.tools/bin`; `drift_and_sync`'s examples, the completion
    candidates, the `arena_studio.py` and `ab.ps1` usage lines now say
    `roblox-kit/modules` and `ServerScriptService.GameSystems` (the container the
    mock world actually builds) instead of `nightloop/src` and
    `ServerScriptService.NightLoop`; `README.md` lost the NightLoop feature row, the
    layout row and the `audit.sh` command, and the rows that stayed had their stale
    counts corrected to what the tree holds — 100 tools, 33 modules, 24 systems, 36
    prefabs, 20 `.rbxmx` models.
- **`SESSION.md` is deleted** (P4-D5). It was a *tracked* file titled "live
  connector credentials" holding machine-local paths, dead tunnel hostnames and a
  NightLoop-era session journal — a credential-shaped file in Git history is a leak
  surface whether or not a secret survived in it, and its own header claimed it was
  gitignored while `CONNECT.md` recorded that it was not. `CONNECT.md` now points at
  the canonical source, `roblox-bridge/bridge.token` (mode 0600, gitignored), and no
  longer asks anyone to record session state in the repo. **If a token was ever
  pasted into `SESSION.md`, run `python setup.py --rotate`** — deleting the file
  does not remove it from history. `roblox-bridge/CHANGES.md` is kept, because
  history is history, with a note that the `patches/ORIGINAL_*.lua` backups it cites
  were removed and now live only in Git history.

## 6.0.0 — Studio Plugin v6 (`ArenaBridge.lua` DockWidget UI + Bulletproof Playtest Stop), 90 MCP Tools, Network Security Auditor, Cutscene Sequencer, and V6 Control Center Overhaul

### Added
- **Roblox Studio Plugin v6 (`ArenaBridge.lua v6.0.0`)**:
  - **Built-in Roblox Studio `DockWidgetPluginGui` Dashboard (`ArenaBridgeDashboardV6`)** + `Arena v6 UI` toolbar toggle button showing live connection status, DataModel role (`edit` / `server` / `client`), Place name/ID, jobs processed/failed counters, last job latency, and 3 in-Studio action buttons (`Force Stop Playtest`, `Clean Temp Runners`, `Reconnect Now`).
  - **Bulletproof Playtest Closing (`handlers["playtest"]`)**:
    - Supports `stop`, `force_stop`, and `cleanup` actions.
    - Attempts `StudioTestService:EndTest(...)` and falls back to `StudioTestService:CanLeaveTest()` + `StudioTestService:LeaveTest()` when Studio is inside a manual F5/F8 playtest or server DataModel.
    - Treats "No test is currently running" / already-stopped states as idempotent success (`stopped = true, alreadyStopped = true`) instead of failing.
    - Self-heals stale `activePlaytestRunning` locks by cross-checking `RunService:IsEdit()` and automatically purges leftover `__ArenaTestRunner_*` temporary `ServerScriptService` scripts via `cleanupTempRunners()`.
  - **Instant Play Peer Eviction (`plugin.Unloading` + `/api/poll?goodbye=1` + `evict_playtest_peers()`)**:
    - When Studio closes a Play Solo / Run session, `plugin.Unloading` sends a `/api/poll?goodbye=1` beacon; `server.py` immediately marks `server`/`client` peers offline (`lastPoll = 0`) and cancels any queued runtime jobs so `get_studio_state` / `list_studios` never show ghost playtest peers.
  - **`plugin_info` Job Type**: Returns live in-Studio telemetry (`pluginVersion`, `jobsProcessed`, `jobsFailed`, `lastJobType`, `lastJobMs`, `dashboardAvailable`, `capabilities`).
- **4 New V6 MCP Tools (bringing `TOOL_SPECS` to 90 tools)**:
  - `manage_plugin_and_playtest`: Inspect connected Studio peer plugin versions (`v6.0.0` vs older `v4.0.0`/`v4.1.0`), query live in-Studio `plugin_info`, install `ArenaBridge.lua v6.0.0` locally, or run `force_stop_playtest` / `evict_stale_peers`.
  - `audit_network_security`: Scan Studio or local Luau scripts for unvalidated `.OnServerEvent` / `.OnServerInvoke` handlers, client-trusted authority parameters (`price`, `currency`, `damage`, `admin`), and missing rate limits, returning a 0–100 `securityScore` and `NetworkGuard` remediations.
  - `build_cutscene_sequence`: Generate keyframed 3D camera cutscene tracks (`boss_awakening`, `safe_room_unlock`, `horror_corridor_reveal`, `victory_dawn_flyover`, `arena_overview`) with 3D waypoint rigs and `CutsceneDirector` Luau modules.
  - `generate_ui_theme_pack`: Generate multi-device responsive `ScreenGui` theme packs (`HorrorBloodMoon`, `CyberpunkNeon`, `FantasyGold`, `MinimalDark`, `StudRetro`) + `UIThemeTokens` Luau modules.
- **Expanded `roblox-kit/` Library (28 Modules, 22 Systems, 30 Prefabs)**:
  - Added 3 new Luau modules (`CutsceneDirector.lua`, `NetworkGuard.lua`, `DialogueSystem.lua`), 2 new drop-in mechanics systems (`mechanics/cutscene-camera`, `mechanics/dialogue-npc`), and 4 new 3D/UI prefabs (`horror_security_camera_rig`, `world_cutscene_stage_rig`, `world_npc_dialogue_kiosk`, `ui_dialogue_cinematic_box`).
- **V6 Control Center UI Overhaul (`server.py`)**:
  - Added `GET|POST /api/plugin-status`, `GET /api/plugin/download` (serves pre-baked `ArenaBridge.lua v6.0.0` with active bridge URL and token), and `POST /api/playtest/force-stop`.
  - Added the **Studio Plugin & Playtest v6 (`#tab-plugin`)** tab, top-bar **⏹ Force Stop Playtest** & **⬇ Plugin v6.0.0** buttons, and automatic per-peer plugin version badges (`v6.0.0 ✓` vs `v4.0.0 ⚠`).

## 5.5.0 — MCP 2026-07-28 & `.well-known` discovery completeness, Cloudflare QUIC→HTTP/2 tunnel resilience, and HTTP security hardening

### Added
- **Zero-auth `.well-known` discovery endpoints**:
  - **SEP-1649 MCP Server Cards** at `GET /.well-known/mcp/server-card.json` and `GET /.well-known/mcp.json`, plus the `mcp://server-card.json` MCP resource (12th registered resource).
  - **RFC 9728 OAuth 2.0 Protected Resource Metadata** at `GET /.well-known/oauth-protected-resource/mcp` and `GET /.well-known/oauth-protected-resource`, paired with RFC 9728 `WWW-Authenticate: Bearer ... resource_metadata="..."` headers on `401` and `error="insufficient_scope"` on `403`.
- **MCP protocol & ergonomics upgrades (`mcp_core.py`, `server.py`)**:
  - **`completion/complete` + `completions` capability** across modern and legacy eras for prompt arguments (`task_id`, `agent_id`, `focus`, `mode`, `root`) and resource templates (`skill://{name}`).
  - **SEP-2243 Base64 header codec (`=?base64?...?=`)** (`encode_mcp_header_value` / `decode_mcp_header_value`) and strict Streamable HTTP validation (`HTTP 400` + `-32020`) for `Mcp-Method`, `Mcp-Name`, and `MCP-Protocol-Version` vs `_meta["io.modelcontextprotocol/protocolVersion"]` mismatches; `HTTP 400` on `-32022` unsupported protocol versions; `405 Method Not Allowed` for `DELETE /mcp` and `GET /mcp` SSE in stateless `2026-07-28`.
  - **Cursor pagination** (`cursor` / `nextCursor`) on `tools/list`, `resources/list`, `resources/templates/list`, and `prompts/list`; human-readable `title` fields across tools, resources, resource templates, and prompts; `resource_link` blocks appended to `apply_skill`, `skill_references`, and `manage_snapshots` responses.
- **Cloudflare Tunnel transport resilience (`tunnel_manager.py`, `setup.py`, `arena_studio.py`)**:
  - `--tunnel-protocol auto|http2|quic` (`BRIDGE_TUNNEL_PROTOCOL`) with automatic `quic` → `http2` fallback when outbound UDP `:7844` is blocked.
  - Named Cloudflare tunnel edge-registration detection (`Registered tunnel connection` / `Connection ... registered`) when `--public-url` is supplied alongside `--tunnel-token`.
  - Strict public `/api/health` verification (`HTTP 200` + JSON `{"ok": true}`), on-demand `probe` (`POST /api/tunnel {"action":"probe"}`, `arena_studio.py tunnel probe`, `bridge_ops(action="tunnel_probe")`), and separation of active `publicUrl` from persisted `lastKnownUrl` while stopped.
  - Immediate `: connected\n\n` SSE byte flush and 15-second `: keepalive\n\n` heartbeats on `/mcp` subscriptions and `/api/events` (plus `Last-Event-ID` resume and `Cache-Control: no-cache, no-transform`) so Cloudflare proxies never buffer or idle-drop streams.
- **HTTP security guards**:
  - Browser `Origin` validation (`403` on untrusted cross-origin requests; configurable allowlist via `BRIDGE_ALLOWED_ORIGINS`), safe `Content-Length` parsing with `BRIDGE_MAX_BODY_BYTES` (`400` / `413`), `X-Content-Type-Options: nosniff`, expanded `Access-Control-Expose-Headers`, and `0o600` file permissions on `bridge.token` across all creation/recovery paths in `setup.py` plus `--mcp-transport http|stdio`.
- **NightLoop horror survival expansion (`nightloop/src/`, `nightloop/client/`) & static analysis library (`nightloop/tools/lib/`)**:
  - Implemented 4 new full horror survival entities (`Breathless.lua` miasma/oxygen suffocation zone, `TickingMan.lua` temporal freeze/movement detector, `Mimic.lua` shapeshifting shadow doppelganger, and `FuseBox.lua` interactive house breaker blackout system) plus `NightModifiers.lua` (`BloodMoon`, `DenseFog`, `Overcharged`, `GlassHouse`, `ChronosNight`, `Ironman`) wired into `Director.lua`, `Config.lua`, and `NightLoopClient.client.lua`.
  - Added `paths.js`, `luau.js`, `luau-transform.js`, and `evaluate.js` modules and `luau-compile` fallback in `check-syntax.js` so `bash nightloop/tools/audit.sh` runs cleanly out of the box across all 23 server + 3 client/tool Luau files.
- **Gameplay Mechanics, Procedural World & Audio Synthesis expansion (`mcp_core.py`, `image_pipeline.py`, `roblox-kit/`)**:
  - Added 4 new MCP tools (bringing `TOOL_SPECS` to **86** tools): `generate_dungeon_layout` (seeded 3D room & corridor layout via Prim's MST + escape loops), `build_gameplay_mechanic` (10 ready-to-install gameplay mechanic bundles), `configure_atmosphere_fx` (8 multi-layer Lighting + post-processing presets), and `synthesize_sound_effect` (12 procedural 16-bit mono PCM `.wav` horror & gameplay SFX).
  - Expanded `roblox-kit/` with 6 new Luau gameplay modules (`StateMachine`, `CooldownManager`, `LootTable`, `QuestTracker`, `CombatPipeline`, `DungeonGenerator` -> **25** modules), 6 new drop-in gameplay systems under `roblox-kit/systems/mechanics/` (`horror-director`, `round-survival`, `stamina-movement`, `inventory-loot`, `combat-abilities`, `weather-cycle` -> **20** systems), 6 new prefabs (`horror_fuse_breaker_station`, `horror_task_generator_machine`, `world_safe_room_shelter`, `world_loot_chest_shrine`, `lighting_horror_blood_moon`, `ui_horror_sanity_vitals_hud` -> **26** prefabs), and 12 new procedural PNG shader presets (**38** total).
- **Web Dashboard & Localhost Asset Library Overhaul (`server.py`)**:
  - Added `GET /api/kit/catalog`, `GET /api/kit/assets`, `GET /api/kit/cloud-icons`, `GET /api/kit/thumbnail/<rel>`, `GET /api/kit/procedural/<preset>.png`, and `GET /api/kit/synth-audio/<preset>.wav`.
  - Fixed `loadKitGallery()` (which previously called `browse_kit` with default `format="summary"`, returning empty arrays) and wired `saveToken()` / `applyHeaderToken()` to reload the Asset Library immediately; added interactive Gameplay Mechanics Builder, HTML5 Canvas 3D Dungeon Map Generator, Atmosphere FX Studio, Procedural WAV Soundboard, and Unified 4,320-Asset Registry Explorer with pagination and thumbnails.

### Fixed
- Fixed `UnboundLocalError` (`header_version`) when `POST /mcp` received malformed JSON (`-32700`).
- Fixed `modern` (`2026-07-28`) `server/discover` and `tasks/*` envelopes (`resultType: "complete"`, `_meta["io.modelcontextprotocol/serverInfo"]`, `MCP-Protocol-Version` response header) and hardcoded `v4.0`/`v5.4.0` strings in the Web Dashboard.
- Fixed `jobs/drill_studio_kill.py` (`reaped_total()` crash on list-typed `/api/metrics` `counters`, and `execute_luau` → `run_luau` job type) and `jobs/measure_tunnel_latency.py` (mapped MCP tool names to valid Studio job types and added `--transport mcp`).
- Removed 12 untracked-experiment scratch JSON/Lua files from `roblox-bridge/`.

## 5.4.0 — the 2026-07-28 MCP era put to work, an opt-in confirmation gate, and Studio's real playtest APIs

> v5.3 taught the bridge to *speak* the 2026-07-28 protocol. v5.4 uses the parts
> of it that change who is in charge — `tools/call` can now stop and ask a human
> (MRTR) instead of either refusing or running unchecked — and ships the three
> Studio testing APIs that the 2026 ecosystem turns on: VirtualInput, the Device
> Simulator and `StudioTestService`. Nothing here is on by default except the new
> tools; the gate needs `--require-confirm`.

### Added
- **`confirm_gate.py`** — a stdlib-only MRTR gate. `tools/call` on a gated tool
  answers `resultType: "input_required"` with an `inputRequests.confirm` elicit
  plus an HMAC-signed, single-use `requestState` that binds the *principal*, the
  method and a digest of the arguments, with a TTL and a nonce. Four modes
  (`off`, `destructive`, `write`, `all`), accept-and-remember allowances,
  `cancelled` / expiry sweeps, counters and a recent-decision ledger. A wrong or
  spent answer re-prompts (`digest_mismatch`, `replayed`, `principal_mismatch`,
  `expired`, `unknown_request`) rather than failing the call.
- **Operator control plane**: `GET|POST /api/confirmations` (status / approve /
  deny / expire), `GET /api/subscriptions`, `POST /api/subscriptions/close`,
  `GET|POST /api/mcp/events`; CLI `arena_studio.py confirmations`,
  `approve <requestId> [--note] [--remember]`, `deny <requestId> [--note]`,
  `subscriptions [--close <id>]`. An agent may always *read* the queue, but
  approving its own parked call is refused with `reason: "operator_only"`.
- **Five launch flags** on `server.py` and `mcp_server.py`:
  `--require-confirm {off,destructive,write,all}`, `--confirm-ttl` (15–900 s),
  `--confirm-allowance`, `--confirm-wait` (legacy blocking path),
  `--auto-task-ms` (promote a slow call to a task handle). Env:
  `BRIDGE_REQUIRE_CONFIRM`, `BRIDGE_CONFIRM_TTL`, `BRIDGE_CONFIRM_ALLOWANCE`,
  `BRIDGE_CONFIRM_WAIT_SECONDS`, `BRIDGE_MCP_AUTO_TASK_MS`, and
  `BRIDGE_CONFIRM_SECRET` (otherwise the bridge signs with its own token).
- **Four tools (75 registered)** backed by real engine APIs, probed before use:
  `simulate_input` (keys, typing, mouse, touch, drags and wheel through
  `UserInputService:CreateVirtualInput()`), `manage_device_simulator`
  (`StudioDeviceSimulatorService`: presets, orientation, resolution, DPI,
  scaling, custom `DeviceConfiguration` profiles), `run_studio_tests`
  (`StudioTestService` run / play / multiplayer 1–8 players with a watchdog and
  a temporary runner Script that is always destroyed), and `playtest_capabilities`
  (which of those the connected Studio build actually exposes, with the exact
  baseline version each needs).
- **Modern-era protocol behaviour**: per-request `_meta` negotiation
  (`io.modelcontextprotocol/protocolVersion|clientCapabilities|clientInfo`, which
  outranks `Mcp-Protocol-Version`), `resultType` on every result, `ttlMs` /
  `cacheScope` on list and read results, `server/discover` echoing the negotiated
  version, `subscriptions/listen` streaming `notifications/resources/updated` on
  the long-lived stdio stream or the SSE `POST /mcp` response, `-32021` when a
  client uses `tasks/*` without declaring the extension, `_meta` log level →
  real `notifications/message` (embedded as `io.modelcontextprotocol/logEntries`
  in single-shot HTTP), OTel `traceparent` / `tracestate` / `baggage` propagated
  into jobs and the audit chain, and `X-Arena-Task` / `X-Arena-Subscription`
  response headers.

### Changed
- `/api/mcp/events`, `POST /api/confirmations` and `/api/subscriptions/close` now
  live in `do_POST` (they were being looked up by `do_GET`, so POST got a 404),
  and each route reads its own body.
- An out-of-band approval may be spent by exactly **one** retry: the nonce is
  consumed when the retry takes the decision, so a second use reports `replayed`.
- `bridge_ops` gate/subscription actions are never gated (an approval is itself
  the authorization step — gating it is circular) and `confirmations` now counts
  as a read action, so an Inspector-only bridge can still show the queue.
- `manage_device_simulator` returns camelCase device rows (the engine's
  `DeviceInfo` is PascalCase), its `action` enum is derived from
  `DEVICE_SIMULATOR_ACTIONS` so schema and validator cannot drift, and `set` is
  documented as the one-job-combines-many-overrides action.
- `simulate_input` refuses instead of pretending: no playtest → per-step
  `reason: "not_playing"`, `ok: false`, and a hint naming `start_play`; a
  `target` that is a `Model` projects its `PrimaryPart` (or first Part) rather
  than erroring; `pinch` explains the one-pointer limit instead of faking it.
- `MUTATING_JOB_TYPES` covers `virtual_input`, `device_simulator` (except
  `status` / `list`) and `studio_tests`, so `--read-only` stays a true Inspector.
- The mock Studio now tracks `playtest_running` (single-world sessions report
  `isRunning` honestly), and a stopped playtest clears its simulated client peer.

- **CI, staged one directory out:** `.github/ci.yml` runs the suite on Python
  3.10 / 3.12 / 3.13, audits that runtime modules stay stdlib-only (a guarded
  optional import with a documented fallback, like Pillow in `image_pipeline`,
  passes), scans every `.lua` for undefined globals, re-checks the kit licence
  manifest, and fails if a doc claims a bridge version other than the one in
  `server.py`. Move it into `.github/workflows/` to activate — that push needs
  the GitHub App to hold the `workflows` permission, which is why it waits a
  directory up. Every step is also a plain local command.

### Verified
- `python3 -B roblox-bridge/test_bridge_mcp.py` → **Ran 64 tests … OK** (was 43):
  19 of them in `TestV54ConfirmationGate` (gate modes, signed state, replay,
  principal binding, task flip, subscriptions, headers, ops surface), plus the
  per-tool coverage contract — every one of the 75 tools is now called in the
  end-to-end fixture *and* recorded in the nested self-test's metrics line.
- `ArenaBridge.lua` v4.1.0 passes `run_luau_check` with no unused locals; the mock
  and the plugin implement the same four job contracts field for field.
- The operator loop was run for real: a parked legacy `write_script` + an approve
  on `POST /api/confirmations` (and via `arena_studio.py approve`, exit code 0)
  let the blocked call complete, and the second retry of a spent token reported
  `replayed`.

## 5.3.1 — make the "frozen console" and "no tunnel" cases explain themselves

> Two support reports drove this patch: a bridge started without `--tunnel`
> printed only the local block (nothing was published), and a console opened
> through the tunnel sat on stale numbers because every `/api` call was `401`.

### Added
- **Console auth banner**: when any API call returns `401`/`403` the page now
  says so and offers a token box (saved in `localStorage`) instead of silently
  keeping old numbers. The header pill switches to `token required` or
  `bridge unreachable` instead of a misleading "Waiting for Studio".
- **Token sources**: `?token=…` / `#token=…` on the dashboard URL, then
  `localStorage`, then the loopback-only `/api/local-boot` value. A token pasted
  once survives reloads and bridge restarts.
- **Stale-tab banner**: the page embeds its own version and compares it with the
  live bridge; a tab opened before an upgrade gets a **Reload** prompt instead of
  half-working UI.
- **`setup.py --dry-run`**: prints the resolved plan without starting anything —
  server command, tunnel intent (`supervised auto` / `external <url>` /
  `not requested`), dashboard URL. `python setup.py --dry-run --tunnel` is the
  fastest way to answer "why did I get no public URL?".
- **Tunnel pre-flight + failure reporting**: `--tunnel` with no `cloudflared` /
  `ngrok` on PATH now warns *before* launch with install commands, a plain run
  says **"Tunnel: not requested"**, and the watcher prints `lastError` + `logTail`
  for `state=error`/`blocked` (it previously only spoke for `unavailable`).

### Changed
- `docs/OPS.md` gained a §1 troubleshooting row pair and a new **§12 Console
  troubleshooting** table ("dashboard doesn't update", "which URL do I give
  Arena") explaining why `/api/local-boot` refuses to hand a token to a forwarded
  request.
- Version `5.3.1` across server, MCP surface, CLI, telemetry, bus, auth, tunnel
  manager and docs; dashboard badge `v5.3`.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — **43 tests pass** (2 new: the
  off-loopback dashboard contract — `/api/local-boot` withholds the token for a
  `CF-Connecting-IP` request, `/api/state` answers `401` without one and `200`
  with one, and the page ships the banner; plus `describe_launch()` covering
  supervised / external / not-requested tunnel plans).

## 5.3.0 — multi-studio fleet, dual-era MCP (2026-07-28 + tasks), animated console

> Unit-tested against the stateful mock Studio with two simulated peers. The
> modern MCP paths were verified against the published 2026-07-28 / 2025-11-25
> specifications; live Studio acceptance (G7/G8) is still operator-only.

### Added
- **Studio fleet (`/api/studios`, `studio_fleet`, `studio://studios`)** — the
  bridge now treats several Studio windows as a managed fleet, the same idea as
  Studio's built-in `list_roblox_studios` / `set_active_studio`:
  `list` returns every peer with `peerId`, place, DataModel, online age, label,
  pinned/default flags and queued job counts; `set_active` pins a default target;
  `clear_active` returns to automatic edit-first routing; `label` names a window.
  Pins and labels persist in `bridge_state/fleet.json`.
- **Pin is a preference, not a gate**: an untargeted job prefers the pinned
  Studio but falls back to `auto` routing the moment that Studio stops polling,
  so closing a window can never stall the queue (covered by a test).
- **Broadcast fan-out** (`POST /api/studios {"action":"broadcast"}`,
  `studio_fleet {action:'broadcast'}`): runs one read-only job on every online
  Studio in parallel and returns per-peer `{ok, status, durationMs, result,
  error}` with fleet-wide totals. Mutating kinds are refused with a `400` — a
  fan-out can never write to every place at once.
- **Dual-era MCP transport**: speaks the modern **2026-07-28** revision as well
  as every legacy revision back to `2024-11-05`. `server/discover` returns
  `supportedVersions` / `capabilities` / `serverInfo` / `instructions` /
  `ttlMs` / `cacheScope`; per-request version negotiation happens through
  `MCP-Protocol-Version` or `_meta`; unknown versions answer `-32022` with the
  supported list; `Mcp-Method` / `Mcp-Name` header/body mismatches answer
  `-32020`; modern results carry `resultType: "complete"` and list results carry
  cache hints. Legacy clients see byte-identical old shapes.
- **Task-augmented tool calls** (MCP tasks, SEP-1686 / SEP-2663): any tool can be
  invoked with `params.task`, returning `{resultType:"task", taskId, status,
  pollIntervalMs, ttlMs}` immediately; `tasks/get`, `tasks/result` (blocking,
  tagged with `_meta` related-task), `tasks/list` and `tasks/cancel` complete the
  lifecycle. Tools advertise `execution.taskSupport: "optional"` and
  `capabilities.tasks` declares `list` / `cancel` / `requests.tools.call`.
- **Console redesign**: sticky multi-studio strip with live chips, pin and
  broadcast controls, animated tab/pane transitions (fade + rise), glass panels
  with gradient accents and hover lift, count-up stat numbers, styled
  scrollbars and a `prefers-reduced-motion` opt-out — all in one self-contained
  document with no CDNs, web fonts or external images.
- **`/api/health`** now reports `studios {count, online, active, routing}`;
  `/api/ops` adds `fleet` and `mcp {protocolVersions, modernProtocol, tasks}`.

### Changed
- `list_studios` keeps its old shape; `studio_fleet` is the richer, pinnable
  view. Any tool already accepted `peerId`, so targeting did not need new
  argument plumbing.
- Dashboard badge `v5.3`, version `5.3.0` across server, MCP surface, CLI,
  telemetry, bus, auth, tunnel manager and docs.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — **41 tests pass** (6 new:
  fleet list/pin/routing/persistence, labels + broadcast + write refusal, the
  `studio_fleet` tool and resource, modern-era discovery/`resultType`/`-32022`/
  `-32020`, the task lifecycle, and the console's fleet strip + motion hooks).
- Modern-protocol behaviour was checked against the 2026-07-28 changelog and the
  tasks SEP; no claim is made about Studio-specific multi-instance inference
  (Roblox's built-in server infers the target from context — this bridge is
  explicit: `peerId` or a pin).

## 5.2.0 — unattended handoff: automatic sweeper, maintenance pause, job/ops resources

> Unit-tested against the stateful mock Studio. Nothing here needs a live peer to
> exercise; the G7/G8 operator evidence is still outstanding (see 5.1.0).

### Added
- **Automatic stale-agent sweeper (`server.py`)**: the reaper thread now also runs
  `sweep_stale()` every `--sweep-interval` seconds (default 300,
  `BRIDGE_SWEEP_INTERVAL`, `0` disables) against agents silent longer than
  `--sweep-offline` (default 900, `BRIDGE_SWEEP_OFFLINE`). A sweep that releases
  work emits `bus.sweep`, appends `bus.sweep` to the audit chain and bumps
  `bridge_agents_reaped_total` / `bridge_tasks_released_total`; a quiet sweep is silent and still counted in
  `bridge_sweeps_total`. Dead peers' tasks now move to a live peer without an
  operator remembering to run `bus sweep`.
- **Maintenance pause (`/api/queue/pause` / `/api/queue/resume`, admin)**: holds
  jobs for Studio while still accepting them — peers stay registered (poll
  answers `{"job":null,"paused":true}`), nothing is cancelled, resume wakes every
  waiting peer and releases the held work. Exposed as
  `bridge_ops {action:'queue_pause'|'queue_resume'}` (`reason` recorded in audit)
  and as **Pause queue / Resume queue** in the Ops Console.
- **`studio://jobs` resource**: queue depth, pause state, sweeper counters, live
  health subset, recent job summaries and per-tool latency in one document.
- **`studio://handoff` resource** (`text/markdown`): the full bus export as a
  paste-ready brief, so an agent can file its handoff with one resource read.
- **`jobLatency` in `/api/ops`**: per-tool `count/p50/p95/max/mean` over the last
  300 completed jobs, computed in-process — percentile visibility without a
  Prometheus scrape. The dashboard prints a one-line summary under the metrics box.
- **Ops Console controls**: **Sweep** on the task board (releases dead peers'
  tasks) plus the pause/resume switch and a sweeper status line.
- **`arena_studio.py queue` CLI**: `status` (pause state, sweeper counters,
  per-tool latency, five most recent jobs), `pause --reason …`, `resume` and
  `clear`, so maintenance mode needs no curl.

### Changed
- `metrics_snapshot()` exports `bridge_queue_paused` and `bridge_sweeps_total`.
- `/api/poll` responses carry `paused` so the plugin can surface maintenance mode.
- `POST /api/ops` accepts `queue_pause`, `queue_resume` and `sweep`.
- Version `5.2.0` across the server, MCP surface, CLI, telemetry, bus, auth,
  tunnel manager and docs; dashboard badge `v5.2`.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — **35 tests pass** (4 new:
  pause holds the exact job and resume reclaims it + admin-only enforcement,
  automatic sweep releases/counts/audits and stays silent when idle, `bridge_ops`
  control actions plus the two new resources, and the `queue` CLI round trip).

## 5.1.0 — partner tasks landed: validated named tunnels, sweeper, incremental briefs, MCP prompt recipes, operator scripts

> Unit-tested against the stateful mock Studio plus a fake tunnel binary.
> **Live Studio acceptance (G7) and the kill-switch drill (G8) still need a real
> peer** — the scripts for both ship here, the evidence does not.

### Added
- **Named-tunnel hardening (`tunnel_manager.py`)**: `validate_named_token()` rejects empty/whitespace/URL/short/junk tokens *before* a process spawns, the supervisor reports `state=error` with an actionable `lastError` (never a silent restart loop), and `/api/tunnel` exposes `namedTokenValid` plus display-only `name`. `setup.py --tunnel-name` passes the label through; it never reaches the cloudflared command line.
- **Stale-agent sweeper (`bus_core.py`)**: `agent_bus {action:'sweep', offlineSeconds:900}` (CLI `bus sweep`) releases `in_progress` tasks owned by agents silent past the threshold, posts one `alert`, bumps `agentsReaped`/`tasksReaped`/`lastSweepAt` in `stats()`, persists the counters, and is a no-op when called twice. Tasks held by live agents are untouched.
- **Incremental handoff briefs**: `export` accepts `since` (cursor) and `summaryOnly`; open tasks are always included, messages and task detail are filtered/omitted, and the cursor is resolved to a wall-clock cutoff from the event log.
- **MCP prompt recipes (`mcp_core.py`)**: `prompts/list` now returns **7** prompts. `multi_agent_handoff`, `bus_standup` and `task_triage` render live roster/task/cursor state through the client and fall back to an explicit "live bus state is unavailable" line when the bridge is offline.
- **Dashboard Ops tab (`server.py`)**: responsive layout at 720 px and below (two-up stat cards, stacked panels, URL wrapping, no horizontal scroll) plus a "Copy MCP config (tunnel)" button that emits a ready `mcpServers` JSON block.
- **Reconnecting event stream**: `EventSource` now retries with 1 → 2 → 4 … 30 s backoff, shows `Reconnecting (Ns)`, resets on success, and never leaks duplicate sources.
- **Operator scripts**: `jobs/measure_tunnel_latency.py` (p50/p95/max per tool, local vs tunnel, JSON out, distinct exit codes for bad token / no peer / total failure), `jobs/live_acceptance.py` (G7 checklist as a script, PASS/FAIL per step plus paste-ready evidence JSON) and `jobs/drill_studio_kill.py` (G8: enqueue, wait for the peer to claim, kill Studio, watch the requeue and `bridge_jobs_reaped_total`).
- **Docs**: `docs/OPS.md` gained §1.1 (named-tunnel runbook with a troubleshooting table), §10 (acceptance + drill procedures and how to read the results) and §11 (latency budget with an explicitly unfilled measurement table).

### Changed
- Version `5.1.0` across the server, MCP surface, CLI, telemetry, bus, auth, tunnel manager and docs.
- `arena_studio.py bus` accepts `sweep`, `--summary-only` and `--offline-seconds`.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — **31 tests pass** (6 new: sweeper + incremental export, prompt rendering/fallback, named-token validation, responsive dashboard + `node --check`, latency-script percentiles/401, operator-script failure modes).
- Live acceptance and the kill-switch drill remain **unverified without a Studio peer**; run them with the scripts above and paste the JSON into `docs/OPS.md` §10.

## 5.0.0 — ops platform: supervised tunnel, agent bus, telemetry, scoped auth

> Implemented and unit-tested against the stateful mock Studio plus a fake tunnel
> binary. Live Roblox Studio acceptance for v5 (real peer, real public tunnel,
> kill-switch drill) is still pending — see `docs/OPS.md` §10 and
> `handoff/GEMINI-4-ARGON.md` tasks G7/G8.

### Added
- **Tunnel supervisor (`tunnel_manager.py`)**: auto-detects cloudflared/ngrok, scrapes the public URL, health-probes `<url>/api/health`, restarts with exponential backoff after exits or repeated probe failures, supports named tunnels (`--tunnel-token`) and externally managed URLs (`--public-url`), reports LAN URLs, and exposes a state machine (`stopped/starting/online/degraded/reconnecting/unavailable/error`) through `GET /api/tunnel` and the Ops tab.
- **Agent Bus (`bus_core.py`, MCP tool `agent_bus`)**: presence registry with heartbeats, direct/broadcast mailbox with cursor inbox and read receipts, and a lease-based task board (priorities, tags, dependencies, artifact handoff, auto-expiring leases) plus a markdown handoff export. HTTP `/api/bus`, CLI `arena_studio.py bus …`, dashboard roster/task UI.
- **Scoped tokens (`auth_core.py`)**: hashed `read`/`write`/`admin` tokens with expiry, revocation and per-token token-bucket rate limits (`429` + `Retry-After`). `bridge.token` remains the admin owner credential. Read tokens cannot call mutating MCP tools (`insufficient_scope`). Admin endpoints `GET/POST /api/tokens`.
- **Resilient job queue**: idempotency keys / `Idempotency-Key`, 0–9 priorities with priority-then-FIFO selection, bounded retries on transient errors, per-job timeouts, and a background reaper that requeues jobs whose claiming peer disappeared.
- **Telemetry (`telemetry.py`)**: counters/gauges/latency histograms with Prometheus exposition (`/api/metrics?format=prometheus`), a sequence-numbered event stream with SSE (`/api/events`, JSON snapshot via `?once=1`), and a SHA-256 hash-chained audit log (`/api/audit`, `?verify=1`) with OS file locking so concurrent writers cannot fork the chain.
- **Ops report & console**: `GET /api/ops`, MCP `bridge_ops`, CLI `ops/metrics/audit/tunnel/tokens`, dashboard **Operations** section (tunnel controls, agent roster, task board, live event stream, metrics, audit verification).
- **MCP surface**: 2 new tools (`agent_bus`, `bridge_ops`) → 70 total, and 3 new resources (`studio://bus`, `studio://ops`, `studio://audit`).
- **Setup/CLI**: `setup.py --tunnel-flavor/--tunnel-token/--public-url` with a URL watcher that prints the tunnel URL once the supervisor reports it; `arena_studio.py` gained `ops`, `metrics`, `audit`, `tunnel`, `tokens` and `bus` commands plus a raw-text request helper.
- **Partner handoff**: `handoff/GEMINI-4-ARGON.md`, `handoff/bus_seed.json` and `tools/seed_agent_bus.py` (idempotent bus seeding, online or offline).
- **Handoff PDFs (`tools/build_handoff_pdfs.py`)**: `handoff/Tunneling-v5-Code.pdf` (complete v5 sources + unified diffs of every touched file, 88 pages) and `handoff/Gemini-4-Argon-Tasks.pdf` (G1–G8 as prompt-ready briefs for a text model, 12 pages). Build-time only: `reportlab` + `pygments`; the bridge runtime stays stdlib-only.

### Changed
- `GET /api/health` stays public and now reports version, uptime, auth mode, tunnel state and agent counts.
- `/api/state`, `/api/peers`, `/api/jobs*` and the new read endpoints require a read-scoped token; loopback read convenience is preserved only for `/api/agent-guide` and job polling reads.
- Auth is still disabled entirely when no token is configured (zero-config localhost), but a configured token is now required on `/mcp` and every write path with no anonymous loopback bypass.
- Runtime state (audit, tokens, bus, last tunnel URL) lives in gitignored `roblox-bridge/bridge_state/`.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — **25 tests pass**, including 6 new v5 tests: role enforcement over REST and MCP, rate-limit 429s, bus presence/mailbox/lease-expiry/handoff export, idempotency + priority + retry + orphan/timeout reaping, Prometheus/SSE/audit-chain tamper detection, and tunnel URL scraping plus the missing-binary path.
- Dashboard JS passes `node --check`; `/api/health`, `/api/ops`, `/api/metrics`, `/api/events` (SSE), `/api/audit?verify=1` and `/api/tunnel` smoke-tested against a live local server.

## 4.0.0 — upgrade in progress

> This entry records implemented work, not a claim of full release acceptance. Live Roblox Studio play-mode, capture, peer, and scratch-place validation remains unverified when no Studio peer is connected. Inventory targets are met; 268 bundled Kenney assets still use explicit pack-level license attestations rather than exact source-file hash matches.

### Added
- Added `build_biome`, which lays out a seeded, undoable part-based biome tile field with named palettes and optional simple decorations; its response explicitly states that it does not edit Terrain voxels.
- Added `build_skybox` with required six-face content inputs and validated optional Atmosphere properties.
- Added `scatter_props` with deterministic disk sampling, spacing checks, safe script stripping, and rollback on placement errors.
- Added the `self_test` MCP tool and `GET /api/self-test` endpoint with an isolated mock regression run, per-tool pass/fail/call-count/timing matrix, human-readable summary, and optional Studio scratch write/read/delete cycle. Studio-dependent work reports `no_peer` as skipped.
- Expanded end-to-end mock coverage for the registered Studio tools, Luau checks/execution, script lifecycle, generated-image import paths, playtest state, peer waits, snapshots, geometry, viewport rendering, UI layout, and scene auditing.
- Added a Windows Luau 0.744 compiler/analyzer installer that verifies the pinned archive SHA-256 before installation; added its MIT license attribution.
- Added `mesh_capabilities`, a Studio-peer runtime probe for MeshPart construction and transient EditableMesh creation/cleanup. It reports probe evidence and never infers support from the Studio version string.
- Added `search_assets`, a peer-free paginated search over the licensed local registry with source, SPDX, provenance, type, and category filters.
- Added a pinned per-file CC0 asset registry, preserved upstream license evidence, generated attribution, SHA-256 validation, resumable codeload fetching with Git-blob verification, and a `verify_licences` CI workflow.
- Expanded the licensed kit to 4,320 registered files across 226 categories: 3,000 fetched images, 500 pinned Kenney GLB models, 50 deterministic 8-bit LDR sky panoramas with six cube-face PNGs each, existing CC0 assets/audio, and repository-authored `.rbxmx` examples. GLB thumbnails are explicitly neutral placeholders, not model renders.
- Added deterministic sky panorama/cube-face generation, waveform and `.rbxmx` preview generation, local contact sheets, and collision-safe Studio `Assets.lua` indexing for repeated image basenames.
- Added `roblox-kit/assets/screenshots/self-test-viewport.png` with a machine-readable sidecar. It demonstrates the peer-free software viewport and HUD regression path; it is explicitly not a live Studio screenshot.

### Fixed and improved
- `luau_check` now supports inline/file/directory inputs, reports binary and Studio validation backends, provides fallback diagnostics, and treats unavailable optional syntax backends as warnings for otherwise valid writes. Invalid source continues to be rejected before Studio mutation.
- Playtest scenarios now fail when runtime peers are missing, confirm client/player routing before client probes, report session survival/stop status, accept a bounded console slice/cursor, and pass the selected peer ID through all scenario jobs. Regression tests cover keep-alive and clean-stop outcomes.
- Property coercion now rejects malformed tagged colors, enums, instance references, and unknown tags rather than silently substituting a default. Build nodes clean up on failure, build transactions roll back created roots, and set/mass-set results report partial failures with `ok:false`.
- Playtest status and stop handling route through edit-mode peers, and playtest death reasons are surfaced. Missing or stale peers fail fast rather than waiting for an unavailable route.
- Fixed the viewport HUD audit call, made HUD inclusion opt-in by default, and added rasterizer/render regression coverage. Fractional UI rectangles and scaled text positions are now safely rasterized instead of raising float-index errors. Native desktop capture is guarded against unsafe execution.
- Merged typed structured UI properties with legacy property data for layout, visibility, sizing, and styling audits. Nested inspections can now retain runtime `AbsolutePosition`/`AbsoluteSize` and `ScreenInsets` values; UI audit and GUI screenshots identify `measuredFrom` as `client` or `derived` and report safe-area policy/insets when available.
- Tightened Z-fighting checks to require actual overlap and collidable surface conditions.
- Made snapshot diff read-only and verified snapshot persistence/reload behavior.
- Added opt-in `saveToRepo` control for generated procedural images so transient image generation need not mutate the repository.
- Made asset lock/Assets.lua regeneration deterministic and write-only-on-change, preventing no-op image imports from touching unchanged repository assets; duplicate basenames now receive stable path-derived keys rather than silently overwriting one another.
- Self-test subprocesses now run with a recursion guard, and their tool matrix flags missing end-to-end fixtures instead of reporting unconditional passes.

### Migration notes
- `capture_viewport.includeHud` now defaults to `false`.
- Syntax validation is best-effort when all validation backends are unavailable: the operation reports warnings and continues, while detected syntax errors still block writes.

### Verification
- `python3 -B roblox-bridge/test_bridge_mcp.py` — 18 tests passed, including the authenticated `GET /api/self-test` endpoint, fractional viewport rasterization, offline no-peer render path, and nested isolated `self_test` run. The registry now exposes 68 tools.
- `python3 -B tools/verify_licences.py` and `python3 -B tools/verify_licences.py --online` — 4,320 assets passed offline checks and live pinned-tree verification: 3,705 raster images, 50 skies, 520 models, and 45 audio files across 226 categories.
- Online pinned-tree audit: 3,656 exact Git-blob matches; 268 Kenney files use pack-level CC0 attestations; 396 items are first-party generated. Asset inventory thresholds (3,000 assets, 8 categories, 500 models, 50 skies) are met. This does not replace live Studio acceptance.
- `./roblox-bridge/tools/check_globals.sh roblox-bridge/ArenaBridge.lua` — no undefined globals (verified earlier in this work).
- Studio scratch-cycle status: skipped when no peer is available. This is not a live Studio acceptance result.
