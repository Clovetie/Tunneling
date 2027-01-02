# v5 Ops Platform — tunnels, multi-agent coordination, telemetry, scoped auth

_Applies to bridge `8.6.5`._

Everything in this document ships in `roblox-bridge/` and is **stdlib-only**
(no pip installs). It layers on top of the v4 MCP + plugin bridge; nothing in the
old workflow breaks.

```
┌─────────────┐   /api/poll   ┌──────────────────────────────┐   /mcp  ┌────────────┐
│ Roblox      │◀─────────────▶│  server.py v5                │◀───────▶│ AI agents  │
│ Studio      │   /api/result │  · job queue (dedupe/retry)  │  HTTP   │ Claude,    │
│ (plugin)    │               │  · scoped tokens + limits    │         │ Gemini,    │
└─────────────┘               │  · agent bus (tasks, mail)   │         │ Codex…     │
                              │  · metrics + audit chain     │         └────────────┘
                              │  · tunnel supervisor         │
                              └───────────┬──────────────────┘
                                          │ cloudflared / ngrok
                                          ▼
                              https://<random>.trycloudflare.com
                              https://<random>.trycloudflare.com/mcp
```

---

## Coordination bus backup (V7 work in progress)

```sh
python3 arena_studio.py bus-backup export bus-2026-12-01.json
python3 arena_studio.py bus-backup import bus-2026-12-01.json  # validation/dry-run
python3 arena_studio.py bus-backup import bus-2026-12-01.json --apply
python3 arena_studio.py bus-backup rollback             # validate rollback dry-run
python3 arena_studio.py bus-backup rollback --apply     # recover pre-restore bus state
```

Export/import filenames are restricted to basenames under `bridge_state/backups/`. Format version 1 backs up the bus state only, caps files at 8 MiB, validates row shapes/bounds and excludes credential-named fields. Common bearer/token assignments in strings are redacted; arbitrary secrets in free-form messages cannot be reliably identified, so review files locally before transfer. Import defaults to dry-run; `--apply` atomically replaces `bridge_state/bus.json` after preserving the current state as a mode-0600 `.pre-restore` file (and refuses to overwrite an existing rollback file). Rollback also defaults to dry-run; `--apply` restores that prior state, preserves the current version as `.post-rollback` for recovery, and removes the consumed rollback file only after replacement. Stop the bridge before restore or rollback to avoid concurrent writes. Telemetry, snapshots, tunnel settings and credentials are out of scope.

## 1. Supervised tunnel

`setup.py --tunnel` now hands the tunnel to a supervisor instead of a one-shot
child process.

```bash
python setup.py --tunnel                      # auto-detect cloudflared or ngrok (QUIC -> http2 fallback)
python setup.py --tunnel --tunnel-protocol http2   # force HTTP/2 behind UDP-blocking firewalls
python setup.py --tunnel --tunnel-flavor ngrok
python setup.py --tunnel --tunnel-token "$CF_TOKEN" --public-url https://mcp.example.com
BRIDGE_PUBLIC_URL=https://mcp.example.com python setup.py   # you run the tunnel
```

```bash
python server.py --tunnel --tunnel-flavor cloudflared --tunnel-protocol auto --port 8077
```

For a double-click menu that covers local startup, quick/named/ngrok tunnels, MCP configuration, diagnostics, and verified updates, use the repository-root `Start Arena Bridge.cmd` and see [LAUNCHER.md](LAUNCHER.md).

What the supervisor does:

**If no URL appears, the terminal now says why.** `GET /api/tunnel` pairs the state
with `lastErrorCode` (`not_requested`, `no_binary`, `blocked_no_token`,
`bad_named_token`, `rate_limited`) and a `remedy` string, and the Ops panel shows the same text. A
tunnel is also refused outright when the bridge has no credential — publishing an
unauthenticated endpoint is not a supported configuration — so the fix for
`blocked_no_token` is to supply one (`--token`, `BRIDGE_TOKEN`, an existing
`bridge.token`, or `setup.py`, which writes one).

That means the local console is protected too, so it collects the credential it
owns through a **one-shot, loopback ticket** rather than asking you to paste it:
`POST /api/local-bootstrap` mints one (60 s, single use, at most 8 outstanding,
minted and redeemed only for a loopback navigation of this console on this exact
`Host:port`) and redeeming it returns `bridge.token`. A ticket is not a credential:
`/api/local-boot` still answers `"token": ""` to an anonymous caller, and a
tunnel/LAN page is refused and asks for the token instead.

| Behaviour | Detail |
|---|---|
| Auto-detect | `cloudflared`, then `ngrok` on `PATH` (install hints surface in the UI/API if absent) |
| URL discovery | Scrapes `trycloudflare.com` / `ngrok` output into a private candidate. It is not returned in `publicUrl`, MCP endpoints, URL history, or log tails until its public health route verifies |
| URL history | Only verified URLs are persisted in the capped `urlHistory` in `bridge_state/tunnel.json` (last 10 with first/last seen + adoption count); `/api/tunnel` and the Operations section expose verified history. Legacy history without a verification marker is ignored |
| Auto-restart | Exponential backoff 1 → 2 → 4 … 30 s with ±25% decorrelation when the child exits. Cloudflare HTTP `429` provisioning failures use a separate 30 → 60 → … 300 s cooldown so retries do not intensify the throttle |
| Retry diagnostics | `rate_limited` identifies Cloudflare throttling; `nextRetryAt` and `retryInSeconds` expose the current automatic retry time while starting or reconnecting, including after stop/start or manual restart. The Ops panel renders the countdown. Final current-process output is retained after exit, but exited output can never publish a URL |
| Child metrics channel | Each cloudflared child is started with `--metrics 127.0.0.1:<port>` and polled every 2 s: `/ready` supplies `readyConnections` and `connectorId`, `/quicktunnel` supplies the assigned quick-tunnel hostname, and `/metrics` stays available for Prometheus. `edgeConnectionsSource` reports whether `metrics` or `stdout` answered; a hostname learned this way is still only a candidate that the public health gate must verify. `BRIDGE_TUNNEL_METRICS=0` disables the channel |
| Graceful shutdown | `--grace-period 5s` (`BRIDGE_TUNNEL_GRACE_PERIOD`) so a restart drains normal in-flight work without inheriting cloudflared's 30 s default and paying the supervisor's kill window instead |
| Edge address family | `--edge-ip-version` from `BRIDGE_TUNNEL_EDGE_IP_VERSION` (`4`, `6` or `auto`). Current cloudflared builds default to `auto`, which can pick IPv6 for the edge and stall on IPv4-only egress |
| Transport capabilities | `/api/tunnel` reports `quickTunnel`, a `limits` block (`sse`, `maxInFlightRequests`, `stableHostname`, `uptimeGuarantee`, `documented`) and a `warnings` array; the doctor adds a `tunnelLimits` check. A Cloudflare Quick Tunnel has no Server-Sent Events and a 200 in-flight request cap, so it cannot carry MCP stream responses, `/api/events` or chat live updates. See [TUNNEL.md](TUNNEL.md) |
| Health probes | A managed candidate must respond directly (redirects are rejected) with HTTP 200 JSON containing `ok: true` and the exact `TUNNEL_VERSION` before it is advertised or persisted. Failed candidates retry every 5 s; a later failed health/version check withdraws a verified URL and requires re-verification. After promotion, probes run every 20 s (`BRIDGE_TUNNEL_HEALTH_INTERVAL`, seconds, 2–600); repeated failures restart the child. `BRIDGE_TUNNEL_PROBE_ON_CONNECT=0` cannot bypass the mandatory readiness gate |
| Latency window | Rolling last-50 probe latencies in `health.latency` (`samples`, `minMs`, `avgMs`, `p50Ms`, `p95Ms`, `maxMs`, nearest-rank); `health.probes` counts probes and `health.versionMatch` reports exact-version agreement |
| Token hygiene | Named-tunnel tokens are scrubbed to `[redacted-token]`; unverified URLs and bare hostnames become `[unverified tunnel URL]` / `[unverified tunnel host]` before process output reaches the in-memory `logTail` |
| Reconnect accounting | `restarts`, `urlChanges`, `onlineSeconds`, `lastError`, `logTail` in `/api/tunnel` |
| LAN sharing | `lanUrls` for phones/tablets on the same Wi-Fi (no tunnel needed) |
| Named tunnel | `--tunnel-token` runs `cloudflared tunnel run --token …` for a stable hostname |
| Kill switch | Operations section buttons or `POST /api/tunnel {"action":"stop"}` |

**A published URL is not a supported transport.** Cloudflare documents two
limits on Quick Tunnels that decide whether a remote agent can work at all: no
Server-Sent Events (the edge buffers `text/event-stream`) and 200 in-flight
requests. This bridge serves MCP stream responses, `/api/events`, chat live
updates and `subscriptions/listen` as SSE, so those endpoints open and then stay
silent through a Quick Tunnel. Plain request/response MCP calls are unaffected.
`/api/tunnel` therefore reports `quickTunnel`, the endpoint's `limits` and a
`warnings` array, `setup.py --tunnel` prints the same note when a Quick Tunnel
goes live, and the doctor's `tunnelLimits` check says it in one sentence. Use a
named tunnel (`--tunnel-token` with `--tunnel-name`) for streaming and for
anything you depend on. Full transport notes and recipes: [TUNNEL.md](TUNNEL.md).

If `cloudflared` sits silently on `Requesting new quick Tunnel on
trycloudflare.com...`, the edge/provisioning request may never answer. The
supervisor treats that as a stall: after `BRIDGE_TUNNEL_STARTUP_TIMEOUT` seconds
without new child output (default 90) or `BRIDGE_TUNNEL_STARTUP_URL_TIMEOUT`
seconds without a usable URL (default 180), it terminates the child, retries with
normal backoff, and falls back from QUIC to `--protocol http2` when the requested
protocol was `auto`. `/api/tunnel` reports `lastErrorCode: startup_stalled`.
Test the transport directly with:

```bash
cloudflared tunnel --url http://127.0.0.1:8077 --protocol http2 --no-autoupdate
```

If HTTP/2 works but auto does not, outbound UDP 7844 is likely blocked. For an
ongoing integration, use the named-tunnel flow below for a stable hostname.

If Cloudflare returns `quick tunnel provisioning failed with status 429`, the local
bridge and binary are working, but Cloudflare is throttling quick-tunnel creation.
Leave the bridge running and wait for the reported automatic retry; repeatedly
stopping or restarting it resets the local cooldown and can prolong the problem.
The manager waits about 30 s before the first retry, then doubles the delay up to
five minutes (with jitter). The cooldown is retained across stop/start and manual
restart actions, so those controls cannot bypass the provider-side throttle. The
Ops panel displays the live countdown. A protocol change cannot bypass this
provisioning limit. For an ongoing integration, use the named-tunnel flow below for a stable
hostname, or run another provider externally and report it with `--public-url`.

**Safety guard:** the bridge refuses to start a tunnel when no token is
configured (state `blocked`, `lastError` explains how to create one), so an
accidental `server.py --tunnel` can never publish an unauthenticated control
surface.

Managed state flow: `stopped → starting` (URL kept private while it is verified)
`→ online → reconnecting → …`. A failed post-promotion check withdraws the URL and
returns it to verification; `unavailable` means no binary was found, and `error`
means the process failed to launch. An explicitly configured external
`--public-url` / `BRIDGE_PUBLIC_URL` remains report-only: it is still reported as
`online` immediately and is not managed or readiness-gated by this change.

### 1.1 Named tunnel with a stable hostname

A quick tunnel prints a new `https://<random>.trycloudflare.com` every restart, so
MCP clients have to be reconfigured. A **named tunnel** gives one permanent
hostname. Cloudflare owns the ingress config; the bridge only runs the connector.

1. **Create the tunnel** (once, in the Cloudflare dashboard):
   Zero Trust → Networks → Tunnels → *Create a tunnel* → Cloudflared → name it
   (e.g. `arena-studio`).
2. **Add a public hostname** in that tunnel:
   subdomain `mcp`, domain `example.com`, service `HTTP` → `127.0.0.1:8077`.
   That mapping is the routing; no CLI flag changes it.
3. **Copy the connector token**: `cloudflared tunnel token arena-studio`, or the
   install command shown by the dashboard. The token is a long base64 value — not a
   URL, not the tunnel UUID.
4. **Run the bridge with the token:**
   ```bash
   python setup.py --tunnel --tunnel-token "$CF_TOKEN" --tunnel-name mcp.example.com
   # or
   python server.py --tunnel --tunnel-token "$CF_TOKEN" --tunnel-name mcp.example.com
   ```
   `--tunnel-name` is **display metadata only** (`/api/tunnel` → `name`); it never
   reaches the cloudflared command line.
5. **Verify:**
   ```bash
   curl -s localhost:8077/api/tunnel | python3 -m json.tool | grep -E 'state|publicUrl|namedTokenValid|name'
   # After public /api/health confirms v8.5.0: state=online,
   # publicUrl=https://mcp.example.com, namedTokenValid=true
   python3 jobs/live_acceptance.py --url https://mcp.example.com --token "$BRIDGE_TOKEN"
   ```

The composed command is exactly
`cloudflared tunnel --no-autoupdate run --token <TOKEN>` — never `--url` (that
flag is for quick tunnels only), and the token is validated *before* the process
spawns.

| Symptom | Cause | Fix |
|---|---|---|
| `state=error`, `Invalid Cloudflare tunnel token: …whitespace / URL / too short` | pasted a URL, a UUID, or a quoted value | re-copy the token from the tunnel's *Install connector* panel, no quotes |
| `401` on `/mcp` through the hostname | the bridge has a token but the client sends none | put `Authorization: Bearer <token>` in the MCP client config (Operations section → *Copy MCP config (tunnel)*) |
| `state=online` but no URL, terminal loops "no public URL yet" | a named-tunnel token is configured (`TUNNEL_TOKEN`/flag) but no hostname is: named connectors never print a URL | pass `--tunnel-name <hostname>` + restart, or clear `TUNNEL_TOKEN` (`Remove-Item Env:TUNNEL_TOKEN`) for a random quick tunnel |
| A `trycloudflare.com` URL still appears | `--tunnel-token` was not passed / env `TUNNEL_TOKEN` empty | check `/api/tunnel` → `named`, `namedTokenValid` |
| `state=unavailable` | `cloudflared` is not on `PATH` | install it, or use `BRIDGE_PUBLIC_URL` for a tunnel you run yourself |

---

## 2. Agent Bus — many agents, one Studio

The bus is how two workers (say Claude, and Gemini 4 Argon through an operator
wrapper) share one place without overwriting each other's work. It stores only
bridge coordination state, never Studio data.

A plain model has no bus identity: it cannot register, claim, or complete. When
the partner is a text model, the operator registers it, claims on its behalf,
pastes the prompt, applies the returned patch, and completes the task with the
artifacts. The prompt-ready briefs live in `handoff/Gemini-4-Argon-Tasks.pdf`
and `handoff/GEMINI-4-ARGON.md`.

```bash
python arena_studio.py bus register --name "Gemini 4 Argon" --role partner
python arena_studio.py bus agents
python arena_studio.py bus post --agent agent-1234 --subject "handoff" --body "take the UI pass" --to "Claude"
python arena_studio.py bus inbox --agent agent-1234
python arena_studio.py bus task-create --title "Polish shop UI" --priority high --tags ui --agent agent-1234
python arena_studio.py bus task-claim --task task-abcd --agent agent-1234
python arena_studio.py bus task-complete --task task-abcd --agent agent-1234 --result "shipped"
python arena_studio.py bus export --out HANDOFF.md
```

Via MCP (works from any client):

```jsonc
{"name":"agent_bus","arguments":{"action":"register","name":"Gemini 4 Argon","role":"partner"}}
{"name":"agent_bus","arguments":{"action":"task_claim","taskId":"task-abcd","agentId":"agent-1234"}}
{"name":"agent_bus","arguments":{"action":"post","agentId":"agent-1234","subject":"blocked",
                                 "body":"Need the Lighting preset approved","to":"Claude","priority":"high"}}
```

### Stale agents and incremental briefs

- `agent_bus {action:'sweep', offlineSeconds:900}` (CLI: `bus sweep --offline-seconds 900`)
  releases every `in_progress` task whose owner has been silent for the threshold,
  posts one `alert` message, and increments `agentsReaped` / `tasksReaped` in
  `stats()`. It never touches tasks held by an agent that is still heart-beating,
  and a second sweep in a row is a no-op.
- `agent_bus {action:'export', since:<cursor>, summaryOnly:true}` renders an
  incremental brief: messages after the cursor only, open tasks always, and one
  line per task with no detail/result/artifacts. Use `stats().cursor` as the
  cursor you hand out.

### Task semantics

| Concept | Rule |
|---|---|
| Statuses | `todo → in_progress → blocked → done / cancelled` |
| Leases | A claim holds a lease (default 900 s). It auto-expires, returning the task to `todo` and incrementing `leaseExpiries` — a crashed agent cannot deadlock the board. |
| Dependencies | `dependsOn` tasks must be `done` before a claim is accepted (`blockedBy` is reported) |
| Double claim | Rejected while another live lease exists — safe for racing agents |
| Priorities | `low / normal / high / critical` |
| Artifacts | `task_complete` accepts file paths/URLs for the next agent |
| Handoff brief | `action:"export"` renders markdown: roster, board (incl. results), recent messages, stats |

Messages support `note / question / answer / handoff / alert / result`, direct or
broadcast, with a cursor (`since`) and read receipts (`mark_read`).

Seed the partner work order with:

```bash
python roblox-bridge/tools/seed_agent_bus.py            # online
python roblox-bridge/tools/seed_agent_bus.py --offline  # writes state dir directly
```

---

## 2.1 Several Studios at once (the fleet)

The bridge has always tracked multiple DataModel peers; v5.3 turns that into a
managed fleet you can address deliberately. Roblox's built-in Studio MCP server
ships the same idea as `list_roblox_studios` + `set_active_studio`; the bridge
mirrors it with one difference that matters for a queue: **a pin is a
preference, not a hard gate** — if the pinned Studio closes, untargeted jobs fall
back to automatic `edit`-first routing instead of stalling.

```bash
curl -s $BRIDGE/api/studios -H "X-Arena-Token: $BRIDGE_TOKEN"            # the fleet
curl -s -X POST $BRIDGE/api/studios -H "X-Arena-Token: $BRIDGE_TOKEN" \
     -d '{"action":"set_active","peerId":"edit-1234"}'                    # pin
curl -s -X POST $BRIDGE/api/studios -H "X-Arena-Token: $BRIDGE_TOKEN" \
     -d '{"action":"label","peerId":"edit-1234","label":"Lobby (main)"}'  # human name
curl -s -X POST $BRIDGE/api/studios -H "X-Arena-Token: $BRIDGE_TOKEN" \
     -d '{"action":"broadcast","type":"ping","timeout":12}'                # fan-out
```

Via MCP:

```jsonc
{"name":"studio_fleet","arguments":{"action":"list"}}
{"name":"studio_fleet","arguments":{"action":"set_active","peerId":"edit-1234"}}
{"name":"studio_fleet","arguments":{"action":"clear_active"}}
{"name":"studio_fleet","arguments":{"action":"broadcast","broadcastTool":"survey_place"}}
```

| Field (from `list`) | Meaning |
|---|---|
| `peerId` / `studioId` | Stable handle for this Studio window — pass it as `peerId` on **any** tool |
| `dm` | `edit`, `server` or `client` DataModel |
| `place`, `placeId`, `gameId` | Which experience is open |
| `online`, `ageSeconds` | Last poll age; `online` means polled within 5 s |
| `pinned`, `defaultTarget` | Which Studio the pin selects, and which one an untargeted job actually reaches |
| `queuedJobs` | Jobs currently addressed to this peer |
| `label` | Human name (empty clears it) |

**Routing rules**

1. Explicit `peerId` on the job/tool → that Studio only.
2. `place_id` → the Studio with that place open.
3. Pinned Studio online → untargeted jobs go there (`routing: "pinned"`).
4. Otherwise `auto`: `edit` DataModels first, then any live peer.

Pins and labels persist in `bridge_state/fleet.json`, so a restart does not
forget which window you were working in. The file is written atomically
(`fleet.json.tmp` → `os.replace`), and a file that cannot be parsed is *not*
silently replaced with defaults: it is moved aside as
`fleet.json.corrupt-<unix ts>`, a warning is emitted (`fleet.load_failed`), and
`GET /api/fleet` reports it as `fleetLoadWarning` so a reset pin is visible
instead of looking like a choice nobody made.

**Broadcast** (`studio_fleet {action:'broadcast'}`) fans one job out to every
online Studio and returns per-peer `{ok, status, durationMs, result, error}`. It
is deliberately restricted to read-only kinds — `ping`, `studio_state`,
`survey`, `inspect`, `search_tree`, `get_properties`, `compare_instances`,
`read_script`, `read_scripts`, `get_console` — so a fan-out can never edit every
place at once. Anything else is a `400 ValueError`, not a silent write.

---

## 3. Scoped tokens & rate limits

`bridge.token` remains the admin owner credential. Mint additive tokens:

```bash
python arena_studio.py tokens create --label "ci" --role write --ttl 86400 --rate 5
python arena_studio.py tokens list
python arena_studio.py tokens revoke --id tok-xxxxxxxx
```

| Role | Can do |
|---|---|
| `read` | state, peers, survey, reads, metrics, audit, bus reads. Mutating MCP tools return `insufficient_scope`. |
| `write` | everything above + jobs, script writes, snapshots, bus writes |
| `admin` | + token minting/revocation, tunnel start/stop, queue clear |

* Tokens are stored **hashed**; only the first 8 chars are kept for display, and
  the full token is shown exactly once.
* Optional expiry (`ttlSeconds`).
* Per-token token-bucket rate limit (`rateLimitPerSecond`, `burst`); over-limit
  requests get `429` with `Retry-After`.
* **Request limits.** Bodies are capped by `BRIDGE_MAX_BODY_BYTES` /
  `--max-body-bytes`: over the cap answers `413`, and a `Transfer-Encoding:
  chunked` body answers `411` (the bridge reads `Content-Length`, so a chunked
  body used to arrive as `{}` — a `400` about a missing field on some routes and
  a *silent no-op* on others). `Expect: 100-continue` is honoured, but only after
  the declared size is checked, so an oversized body is refused before it is
  uploaded. Concurrency is capped too (default 64 in flight,
  `BRIDGE_MAX_CONCURRENT_REQUESTS` or `create_http_server(max_concurrent_requests=…)`);
  beyond it a new connection gets `503` + `Retry-After: 1` immediately, counted in
  `bridge_http_rejected_total` with one `http.saturated` warning per second.
* Every rejection is counted in `bridge_auth_rejections_total{code,path}`.
* Token state lives in `bridge_state/tokens.json` (mode 600, gitignored).

```bash
curl -H "Authorization: Bearer arb_…" http://127.0.0.1:8077/api/state
curl -X POST -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
     -d '{"action":"create","label":"viewer","role":"read","ttlSeconds":3600}' \
     http://127.0.0.1:8077/api/tokens
```

---

## 4. Resilient job queue

| Feature | How to use |
|---|---|
| Idempotency | `POST /api/jobs {"idempotencyKey":"build-ui-42"}` or the `Idempotency-Key` header. Repeat submissions return the original job; `deduplicated` counts the hits. |
| Priority | `"priority": 0..9` (0 = highest). Selection is priority then FIFO, so a critical probe jumps ahead of a bulk build. |
| Retries | `"maxRetries": 1..5`. Transient failures (peer disappeared, timeout, connection reset, explicit `"retryable": true` in the result) requeue the job instead of failing it. |
| Timeouts | `"timeout": 60` seconds. The reaper fails stuck jobs and emits `job.timeout` into the audit chain. |
| Orphan recovery | A job claimed by a peer that stopped polling for >20 s is requeued automatically (`bridge_jobs_reaped_total`, `job.requeued_orphan` event). |
| Crash-loop cap | Orphan recovery is bounded: after `max(2, maxRetries + 2)` *claims* the job fails with `peer_crash_loop after N attempts…` instead of being requeued forever, its waiter is woken with that error, and the outcome is counted (`bridge_jobs_crash_loop_total`), emitted (`job.crash_loop`, level `error`) and audited (actor `reaper`). `reap_jobs()` reports `{recovered, timedOut, crashLoops}`. |
| Cancellation | `POST /api/jobs/<id>/cancel`, queue-wide `POST /api/queue/clear` (admin). |
| Maintenance pause | `POST /api/queue/pause {"reason":"asset import"}` (admin) stops *handing* jobs to Studio while new work keeps queueing; peers stay registered (`/api/poll` returns `{"job":null,"paused":true}` every 8 s). `POST /api/queue/resume` releases the held work and wakes waiting peers. MCP: `bridge_ops {"action":"queue_pause"\|"queue_resume"}`; dashboard: **Pause queue** button in the Ops Console; CLI `python arena_studio.py queue pause --reason "asset import"` / `queue resume` / `queue status`. Nothing is cancelled by a pause. |
| Dead-peer handoff | `POST /api/bus {"action":"sweep"}` releases tasks leased by agents silent for `offlineSeconds` (default 900) so a live peer can claim them immediately; `POST /api/ops {"action":"sweep"}` and `bridge_ops {"action":"sweep"}` do the same. |

---

## 5. Observability

**Metrics** — `GET /api/metrics` (JSON) or `?format=prometheus`:

```
bridge_jobs_enqueued_total{type="write_script"}
bridge_jobs_total{type="ping",dm="edit",outcome="ok"}
bridge_job_duration_ms{...} p50/p90/p95/p99, count, sum
bridge_job_retries_total, bridge_job_dedupe_total, bridge_jobs_reaped_total
bridge_jobs_crash_loop_total, bridge_http_rejected_total
bridge_queue_depth, bridge_peers_online, bridge_agents_online, bridge_tasks_open
bridge_auth_rejections_total{code,path}, bridge_token_requests_total
bridge_tunnel_online, bridge_queue_paused, bridge_sweeps_total
bridge_agents_reaped_total, bridge_tasks_released_total, bridge_uptime_seconds
```

```bash
python arena_studio.py metrics
python arena_studio.py metrics --prometheus | curl --data-binary @- http://pushgateway/api/v1/metrics/job/bridge
```

**Live events** — `GET /api/events` is a Server-Sent Events stream (sequence ids,
`since`/`kinds` filters, keepalives). `?once=1` returns a JSON snapshot for CLIs.

**Audit log** — append-only JSONL with a SHA-256 hash chain. Every mutating job,
token action, tunnel action, queue clear and auth rejection is recorded.

```bash
python arena_studio.py audit --limit 20
python arena_studio.py audit --verify
```

`verify` recomputes the whole chain and reports the first broken entry
(`prev-hash mismatch` = insertion/removal/reorder, `content hash mismatch` = edit).
Appends take an OS file lock and adopt the on-disk head, so two processes cannot
silently fork the chain.

**Ops report** — `GET /api/ops` bundles health, tunnel, bus, metrics, open tasks,
recent jobs and audit head, plus four v5.2 blocks:

* `queue` — `{paused, reason, pausedAt, depth}`: the maintenance switch and how
  much work it is holding.
* `sweeper` — `{intervalSeconds, offlineSeconds, lastSweep, sweeps, tasksReaped, agentsReaped}`:
  the automatic stale-agent sweep, which runs on the reaper thread every
  `--sweep-interval` seconds (default 300, `BRIDGE_SWEEP_INTERVAL`, `0` disables)
  and releases tasks from agents silent longer than `--sweep-offline`
  (default 900, `BRIDGE_SWEEP_OFFLINE`).
* `jobLatency` — per-tool `{count, p50, p95, max, mean}` wall time over the last
  300 completed jobs, computed in-process (no Prometheus needed) and shown as a
  one-line summary under the dashboard metric box.
* `fleet` — the same document as `GET /api/studios` (per-Studio `online`,
  `pinned`, `defaultTarget`, `queuedJobs`, labels).
* `mcp` — `{protocolVersions, modernProtocol, tasks}`: which protocol eras the
  bridge speaks and how many task-augmented calls are tracked.
* `recentJobs` / `openTasks` — unchanged, newest first.

**Dashboard.** The Control Center uses grouped navigation and responsive workbenches. The Operations section keeps a sticky **studio strip** under the header with one chip per connected Studio (online dot, place, DataModel badge, pin button, broadcast ping), reduced-motion support, and live posture reporting. No external assets, fonts or CDNs are required.

The dashboard's **Operations** tab renders it live, and adds
three operator controls: **Pause queue / Resume queue**, **Sweep** (release dead
peers' tasks) and the per-task **Claim / Done** buttons that post as
`web-operator` (or whatever `arena_agent_id` the browser has stored).

---

## 6. REST reference (v5 additions)

| Method & path | Role | Purpose |
|---|---|---|
| `GET /api/ops` | read | consolidated ops report |
| `GET /api/policy` | read | effective security posture + computed risks (v6.1.0) |
| `GET /api/metrics[?format=prometheus]` | read | metrics |
| `GET /api/events[?once=1&since=&limit=&kinds=]` | read | SSE stream / snapshot |
| `GET /api/audit[?limit=&verify=1]` | read | audit tail / chain verification |
| `GET /api/bus?action=…` | read | bus reads (stats, agents, inbox, tasks, feed) |
| `POST /api/bus` | write | register, post, task_* mutations, export |
| `GET /api/workflow[?lane=&status=&includeDone=&limit=]` | read | workflow canvas snapshot (v6.5) |
| `POST /api/workflow` | read/write | `board`, `scorecard`, `brief` (read); `push_task`, `push_directive`, `claim`, `assign`, `pull_result`, `review` (write) |
| `GET /api/tunnel` | read | tunnel status |
| `POST /api/tunnel` | admin | `start` / `stop` / `restart` |
| `GET /api/tokens` | admin | list tokens (never returns hashes) |
| `POST /api/tokens` | admin | `create` / `revoke` / `roles` |
| `POST /api/ops` | admin | `reap`, `queue_clear`, `queue_pause`, `queue_resume`, `sweep` |
| `POST /api/queue/pause` | admin | hold jobs for maintenance (`reason` recorded in audit) |
| `POST /api/queue/resume` | admin | release held jobs and wake waiting peers |
| `GET /api/studios` | read | fleet: peers, labels, pin, routing, queued counts |
| `POST /api/studios` | write/admin | `set_active`, `clear_active`, `label`, `broadcast` (broadcast needs `write`) |
| `POST /api/jobs` | write | + `idempotencyKey`, `priority`, `maxRetries`, `timeout` |

`GET /api/health` stays public (no place data, no secrets) so tunnels and uptime
monitors can probe it.

### 6.1 `GET /api/policy` — read this before you expose the bridge (v6.1, P5-M2)

```bash
curl -sS -H "Authorization: Bearer $BRIDGE_TOKEN" http://127.0.0.1:8077/api/policy | python3 -m json.tool
# same document three ways, from one function (BridgeState.policy_report):
#   GET /api/policy      — REST, read scope (anonymous gets 401; /api/health stays the public probe)
#   mcp://bridge/policy  — MCP resource
#   bridge_ops {"action":"policy"} — MCP tool, classified as a read, so it stays ungated
```

| Field | What it answers |
|---|---|
| `riskLevel` | `ok` / `medium` / `high` / `critical` — **must the operator act now?** Only actionable severities set it; `review` and `info` items still appear in `risks` |
| `exposed` | one boolean: open auth, a public bind, or a published tunnel without auth |
| `risks[]` | `{id, severity, message, fix}` worst first. Every entry carries a `fix` that names a real flag |
| `auth.mode` | `scoped` or `open`; `auth.tokens.byRole` counts by role. **No token values and no prefixes** — a prefix is `raw[:8]`, and this route is read-scope while `/api/tokens` is admin-only |
| `confirmGate` | the mode *in force*, the tools it covers, and `destructiveNotGated` — tools annotated `destructiveHint` that the curated set misses |
| `network.bind` | the host and port of the **bound socket**, plus `public`/`loopback` |
| `network.cors` | the allowlist, and what an empty one means (same-origin: the bridge's own `Host` and the active tunnel URL — not "no origins") |
| `network.maxBodyBytes` | the request body ceiling (`BRIDGE_MAX_BODY_BYTES`, default 32 MB) |

Two findings this route exists to surface, both of which were invisible before it:

- **`gate_mode_unrecognised` (critical).** `--require-confirm` accepts `off | destructive |
  write | all` and silently falls back to `off` for anything else, so `--require-confirm=always`
  leaves the bridge ungated while the operator believes a human is in the loop. The report
  compares what was asked for with what is in force and says so.
- **`destructive_not_gated` (review).** Annotation-versus-gate drift, computed live. It found
  `require_fresh`: `destructiveHint: true`, its own description says "module initialization and
  probe code can have side effects outside the clone … may need confirmation", and `write`/`all`
  modes gated it — but `destructive` mode keys on `CONFIRM_GATED_TOOLS`, which did not list it,
  so that mode let arbitrary probe code through. It is listed now.

---

## 7. MCP surface changes

_Historical: the counts below are what each v5.x release changed, in the words of that
release. Today's surface is generated rather than hand-counted — `docs/FACTS.md`,
rewritten by `python3 -B tools/emit_facts.py` and verified by `--check`._

* **71 tools** (was 68 at v5.0): `agent_bus`, `bridge_ops` and `studio_fleet`.
* **7 prompts** (was 4): `multi_agent_handoff`, `bus_standup` and `task_triage`
  render live bus state (roster, task board, cursor) and fall back to a one-line
  "live bus state is unavailable" note when the bridge is offline.
* **11 resources** (was 5 at v4, 8 at v5.0): `studio://state`, `peers`,
  `console`, `selection`, `survey`, `bus`, `ops`, `audit`, plus v5.2's
  `studio://jobs` (queue depth, pause state, sweeper counters, recent jobs and
  per-tool p50/p95), `studio://studios` (the fleet) and `studio://handoff` (the
  bus export as markdown — `text/markdown`, paste-ready brief for the next agent
  or human).
* **Dual-era protocol.** The server speaks the modern **`2026-07-28`** revision
  and every legacy revision back to `2024-11-05`:
  * `server/discover` returns `supportedVersions`, `capabilities`, `serverInfo`,
    `instructions`, `ttlMs` and `cacheScope` — no handshake required.
  * A modern client can send any request first and put its version in the HTTP
    `MCP-Protocol-Version` header or in per-request
    `_meta["io.modelcontextprotocol/protocolVersion"]`; an unknown version gets
    `-32022` with the supported list, and `Mcp-Method` / `Mcp-Name` headers that
    disagree with the JSON-RPC body get `-32020`.
  * Modern responses carry `resultType: "complete"`; list results carry
    `ttlMs: 60000` and `cacheScope: "private"`. Legacy clients see the old shape,
    unchanged.
* **Task-augmented tool calls.** Any tool can run as a task:
  ```jsonc
  {"method":"tools/call","params":{"name":"survey_place","arguments":{},"task":{"ttl":600000}}}
  // → {"resultType":"task","taskId":"task-…","status":"working","pollIntervalMs":1000,"ttlMs":600000}
  {"method":"tasks/get","params":{"taskId":"task-…"}}      // working → completed / failed
  {"method":"tasks/result","params":{"taskId":"task-…","timeoutMs":120000}}
  {"method":"tasks/list"}  {"method":"tasks/cancel","params":{"taskId":"task-…"}}
  ```
  `tasks/result` blocks until the task is terminal (or the timeout) and tags the
  payload with `_meta["io.modelcontextprotocol/related-task"]`. Tools advertise
  `execution.taskSupport: "optional"`, and `capabilities.tasks` declares
  `list`, `cancel` and `requests.tools.call`. Cancelling marks the task
  `cancelled`; the in-flight Studio job still finishes and its result is dropped.
* **Fleet tool**: `studio_fleet` (`list`, `set_active`, `clear_active`, `label`,
  `broadcast`) plus the `studio://studios` resource.
* **v6.5 — workflow canvas** (110 tools): `workflow_board` reads one snapshot of
  agents/tasks/lanes/edges and drives the push/pull loop (`push_task`,
  `push_directive`, `claim`, `assign`, `pull_result`, `review`);
  `workflow_brief` renders the same board as markdown/text/HTML. `GET`/`POST
  /api/workflow` back the dashboard's **Workflow** tab. Task results now carry
  `pulledAt`/`pulledBy` and a `review` verdict; `changes_requested` reopens the
  task as `todo`. See `docs/WORKFLOW.md`.
* Read-scoped tokens see mutating tools as blocked, both in `tools/call` and in
  the returned `isError` payload (`reason: insufficient_scope`).

```jsonc
{"name":"bridge_ops","arguments":{"action":"status"}}
{"name":"bridge_ops","arguments":{"action":"metrics","format":"prometheus"}}
{"name":"bridge_ops","arguments":{"action":"audit_verify"}}
{"name":"bridge_ops","arguments":{"action":"tunnel_restart"}}
{"name":"bridge_ops","arguments":{"action":"queue_pause","reason":"asset import"}}
{"name":"bridge_ops","arguments":{"action":"queue_resume"}}
{"name":"bridge_ops","arguments":{"action":"sweep"}}
```

`bridge_ops` actions: `status`, `metrics`, `audit`, `audit_verify`, `events`,
`tunnel`, `tunnel_probe`, `tunnel_history`, `tunnel_start`, `tunnel_stop`,
`tunnel_restart`, `queue_pause`
(`reason`), `queue_resume`, `queue_clear`, `sweep`, `reap`. `tunnel_history` is
read-only: it returns the persisted URL-rotation history, recent health/latency
stats and reconnect accounting without touching the tunnel.

---

## 8. Filing & state

All runtime state is gitignored under `roblox-bridge/bridge_state/`:

```
bridge_state/
├── audit.jsonl     # hash-chained audit (append-only)
├── tokens.json     # hashed scoped tokens (0600)
├── bus.json        # agents, messages, tasks
├── fleet.json      # Studio pins & labels (atomic write; a bad file is kept as
│                   #   fleet.json.corrupt-<ts> and reported as fleetLoadWarning)
├── reports/        # `workflow_brief write=true` documents (path-confined)
└── tunnel.json     # last known public URL
```

Override with `--state-dir` or `BRIDGE_STATE_DIR`.

---

## 9. Tests

```bash
python3 -B roblox-bridge/test_bridge_mcp.py          # 401 tests, ~368 s
bash roblox-bridge/tools/check_globals.sh roblox-bridge   # undefined Luau globals
python3 -B tools/verify_licences.py                  # kit asset licence manifest
python3 roblox-bridge/image_pipeline.py --check      # committed asset manifest
                                                     #   matches the tree (exit 1
                                                     #   on drift, writes nothing)
node roblox-bridge/tools/dashboard_harness.js        # dashboard XSS contract
bash tools/check_lint.sh                             # ruff gate + blind-except
                                                     #   ratchet (exit 2 = ruff not
                                                     #   installed; see pyproject.toml)
python3 -B tools/emit_facts.py --check               # docs/FACTS.md and every doc
                                                     #   claim agree with the tree
bash tools/check_secrets.sh                          # no credential, state file or
                                                     #   private key is tracked
```

`make ci` runs all of the above plus the Luau scan over `roblox-kit/{modules,systems}`,
in the same order CI does. For the inner loop, `test_bridge_mcp.py` takes `--fast`
(every test, minus the two nested self-test suite runs: ~71 s instead of ~215 s) and
`--unit` (the offline classes only, no port bound: 63 tests in ~2 s), and accepts test
names — `python3 -B test_bridge_mcp.py TestV61SnapshotRestore` runs just that class.

`.github/workflows/ci.yml` is **active** and runs exactly those, as five job definitions
(eight jobs once the matrix expands): `bridge-suite` (`make test`, on Python 3.10, 3.11,
3.12 and 3.13, with a stdlib-only import audit and the log/upload of failures),
`lint` (`make lint`: ruff plus the blind-except ratchet), `studio-plugin` (`make luau` and
the two plugin pre-flight tests), `kit-and-docs` (`make verify kit docs-check secrets`) and
`dashboard` (`make harness` on node 22). Nothing in it is a command CI invented: each job
runs the same `make` target a contributor runs locally, so "green in CI" and "green on my
machine" cannot drift apart.

v6.1 coverage added on top: the P0 security sweeps (gate parity on both
transports, the credential sweep over every route, path/URL confinement over every
file-shaped tool argument, CSP + static-asset policy, the declared route policy)
and the P1 reliability items — a capped peer crash-loop, fleet state surviving a
corrupt file and a crash mid-write, chunked/`Expect: 100-continue`/oversized
bodies and the bounded worker pool, manifest regeneration that is byte-identical
and refuses to write under `--check`, and snapshot restore keeping dotted
instance names while reporting a partial failure. The P3 additions are the three offline
classes: `TestV61RendererGoldens` (five hashed scenes, so a silent change to the software
rasteriser is a diff and not a mystery), `TestV61KitIntegrity` (the kit's four descriptions
of itself — `registry.json`, the files on disk, `asset-lock.json` and `modules/Assets.lua` —
must agree) and `TestV61OperatorScriptSmoke` (`jobs/*.py` and `tools/*.py`: `--help` works
and writes nothing, no network at import time, a missing optional dependency says so).

v5 / v5.1 / v5.2 / v5.3 coverage: scoped roles over HTTP and MCP, rate-limit 429s, bus presence/
mailbox/lease expiry/handoff export, stale-agent sweeping, incremental
(`since` / `summaryOnly`) handoff briefs, MCP prompt rendering with live bus state
and the offline fallback, named-token validation, idempotency, priority ordering,
retry-then-fail, orphan requeue, timeout reaping, Prometheus exposition, SSE
snapshot, audit tamper detection, responsive Operations section + `node --check` of the
dashboard script, the latency script (percentiles, 401 path), the two operator
scripts' failure modes, tunnel URL scraping and the missing-binary path, and
v5.2's maintenance pause (jobs held, admin-only, resume reclaims the same job),
the automatic sweeper (release + metric + audit entry, silent no-op, idempotent),
per-tool latency percentiles, the `studio://jobs` / `studio://handoff` resources,
the `arena_studio.py queue` CLI round trip, and v5.3's fleet (list, pin, routing
fallback when the pin goes offline, persistence across a restart, labels,
broadcast fan-out with per-peer results, refusal of write kinds), the modern MCP
era (`server/discover`, `-32022`, `-32020` header mismatch, `resultType`), and the
task lifecycle (`tools/call` + `task`, `tasks/get`, `tasks/result`, `tasks/list`,
`tasks/cancel`); v5.4 adds 19 tests for the confirmation gate and subscriptions
(mode scoping, signed state, digest and single-use enforcement, principal binding,
deny/expiry accounting, the task flip to `input_required`, `subscriptions/listen`
on both transports, the CLI/REST approval loop, `X-Arena-Task` and the health /
ops / metrics surface), the four playtest tools end to end against the mock
(including "no playtest running" refusals and device-profile application), the
`--read-only` guard over the new job types, and a coverage contract that fails the
suite if any registered tool stops being exercised.

## 10. Live acceptance and drills

Both checks below need a real Studio peer; the sandbox that builds this repo cannot
provide one, so the runs are recorded here by the operator, never simulated.

### 10.1 Acceptance run (G7)

```bash
python3 jobs/live_acceptance.py --url http://127.0.0.1:8077 --token "$BRIDGE_TOKEN" \
    --self-test --json-out handoff/live-acceptance.json
# through the tunnel instead of loopback:
python3 jobs/live_acceptance.py --url https://mcp.example.com --token "$BRIDGE_TOKEN"
```

The script checks, in order: bridge reachable + version, a Studio peer is attached,
`/api/tunnel` is `online` with a URL, the public URL answers `/api/health` with the
same version, `bridge_ops.status` through `/mcp` reports `studio_connected=true`,
`get_studio_state` works through the tunnel, the optional full `self_test`, and the
audit chain still verifies. It prints PASS/FAIL per step and exits non-zero on any
failure, so it can gate a release.

For a long modern MCP `tools/call` (including `self_test`), the bridge returns a task handle before doing the work when its estimate exceeds the 90-second HTTP window. Poll `tasks/get` using that `taskId`; collect the result after its status is terminal. Clients without task capability metadata still receive the task handle on modern protocol requests. Legacy protocol calls retain their inline contract and may still be unsuitable for an HTTP edge with a short response timeout; prefer a modern MCP session for long work.

Paste the emitted JSON under **Live acceptance**:

```jsonc
// handoff/live-acceptance.json (produced by the command above)
{
  "kind": "live-acceptance",
  "verdict": "pass",            // <- what the operator observed
  "steps": [ /* per-step PASS/FAIL with the measured values */ ]
}
```

### 10.2 Kill-switch drill (G8)

```bash
python3 jobs/drill_studio_kill.py --token "$BRIDGE_TOKEN" \
    --json-out handoff/kill-switch-drill.json
```

The drill enqueues a 25-second `execute_luau` job, waits for Studio to claim it,
then asks you to **stop Studio** (close the place, disable the plugin, or drop the
network). It watches `/api/jobs/<id>` and `/api/metrics` and passes when the job is
requeued (`status` back to `queued`, `attempts` incremented) or
`bridge_jobs_reaped_total` moves. The reaper only considers a peer gone after the
peer stops heart-beating (20 s grace), so expect a ~30 s window.

| Result | Meaning |
|---|---|
| `verdict: pass`, job `queued` then `done` | reaper requeued the orphan and Studio picked it up on reconnect |
| `verdict: pass`, `reaped delta > 0` | job was reaped by the timeout/requeue path |
| `verdict: fail` | the job stayed `running`; check the bridge log for `job.requeued_orphan` events |

### 10.3 Kit audits and TestEZ specs (P5-M1, operator-verify)

Three tools landed in v6.1.0 whose *live* halves this repository cannot exercise: the two
audits are testable offline and are covered in `test_bridge_mcp.py`, but
`run_testez_suite` only means something against a real Studio, and nothing here executes
Luau. Run these once against a live peer and record what you saw.

```bash
BRIDGE=http://127.0.0.1:8077          # or your tunnel URL
call() { curl -sS -X POST "$BRIDGE/mcp" -H "Authorization: Bearer $BRIDGE_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}"; }

# 1. Is the kit self-consistent? Read-only, no peer needed, ~1 s (add verifyHashes for ~2 s).
call audit_kit_integrity '{"verifyHashes":true}'
#    Expect "ok": true, checked.registryRows 4320, lockEntries 3800, assetsLuaUris 3800,
#    manifestChecked true, every *Total 0. Any non-zero total names what to fix.

# 2. Does the open place point at assets the kit no longer ships? Needs a peer.
call audit_asset_references '{"path":"game","maxScripts":200}'
#    Expect missingKitAssets [] for a place built from the kit. Each finding carries
#    "where" (Path.Property or Path:line) so you can go straight to it.

# 3. Do the kit's own specs pass? Confirm-gated: with --require-confirm the call returns a
#    pending requestId first, and you approve it (see 13.1).
call run_testez_suite '{"testsDir":"roblox-kit/systems/liveops/leaderboard/tests"}'
call run_testez_suite '{"testsDir":"roblox-kit/modules/tests","keepContainer":true}'
```

| Field | What it tells you |
|---|---|
| `installed`, `specs` | how many `*.spec.lua` were copied into the scratch container |
| `session.suites`, `passed`, `failed` | the `StudioTestService` result — the actual verdict |
| `runner` | **`bundled-shim` means your place has no TestEZ**, so the run used the subset shim. A green run under the shim is not a green run under TestEZ. Install TestEZ (or pass `testezPath`) and re-run for an authoritative result |
| `shimGaps` | specs using TestEZ features the shim lacks; those assertions would never run, so a green report would mean nothing |
| `containerRemoved` | `true` normally. Anything else names a Folder to delete yourself |

Afterwards `ServerStorage.ArenaTestSuites` must be gone (unless you passed
`keepContainer`), and `git status --porcelain roblox-kit/` must still be empty — the tool
writes into the place, never into the repository.

### 10.4 Posture and triage prompts (P5-M2/M3, operator-verify)

`GET /api/policy` (see 6.1) and `mcp://bridge/policy` are the measurement; the three v6.1.0
posture prompts are what to *do* with it. Each one renders live state into the prompt text as it is
fetched, so an agent reading it is reading the bridge rather than a document that went stale
last release.

```bash
BRIDGE=http://127.0.0.1:8077
prompt() { curl -sS -X POST "$BRIDGE/mcp" -H "Authorization: Bearer $BRIDGE_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"prompts/get\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}"; }

# The security review: posture rendered in, P0-S1..S6 checklist, evidence per claim.
prompt security_review '{}'
prompt security_review '{"focus":"cors and tunnel exposure"}'

# Kit drift, safest repair first. Offline — this one renders real numbers with no peer at all.
prompt kit_integrity_triage '{}'

# Spec-first kit system: what to write, what CI can prove, what only Studio can.
prompt testez_first_workflow '{"system":"liveops/leaderboard","behaviour":"page clamping"}'
```

| Line in the rendered prompt | What it tells you |
|---|---|
| `riskLevel: ok \| exposed: False \| actionable risks: 0` | the headline from `policy_report()`. `riskLevel` is the worst **actionable** severity, so `ok` here means no critical/high/medium risk — review and info rows are counted separately, not folded in |
| `confirm gate: write covering 34 tools + job kinds ['run_luau']` | the mode **in force**, not the one you asked for. If you passed `--require-confirm=always` this line still reads `off`, because `mode_from_env` silently falls back; that mismatch is itself a `critical` risk (`gate_mode_unrecognised`) |
| `bind: 127.0.0.1:8077 (loopback)` | read off the socket that was actually bound, not off the flag |
| `CORS allowlist: []` | an empty allowlist means *same-origin only* — the bridge's own `Host` header plus the active tunnel URL — not "any origin" |
| `hashes sampled: 0` | hashing was off for that read. **Zero mismatches here means nothing was hashed, not that nothing is wrong.** Re-run with `verifyHashes: true` |
| `Specs CAN be executed against this peer with run_testez_suite` | a Studio peer is attached. Absent that line, the prompt says so explicitly instead of implying it |

### 10.4b Entry briefs (`*_entry`) — what an agent opens first

The other six of the sixteen prompts are session openers rather than checklists:
`arena_entry`, `build_entry`, `research_entry`, `ops_entry`, `fleet_entry` and
`no_pc_entry`. `prompts/list` advertises them **first**, because a client that renders
the list in order should offer the session starter before the task workflows. Each takes
the same two optional arguments — `task` (omitted means "infer it from chat and the board")
and `effort` (`quick` | `standard` | `deep`, default `standard`, unknown values clamp to
`standard`).

What every brief repeats, deliberately, because an agent may open exactly one of them:

- **The operator is in the room.** A human message arrives as
  `operatorLiveChat.unreadMessages` (with `pinnedDirectives`) inside every tool result.
  The reply is `operator_chat {"action":"reply","message":…,"replyTo":<id>}`; `send` is
  only for opening a conversation, `priority:"high"` for a block, `poll` after a context
  reset, `ack` to clear. A reply may not be claimed unless the call returned
  `ok: true`. Humans get `operator_chat`; other agents get `agent_bus`.
- **The effort ladder** (quick/standard/deep) states what stops each rung, so "done"
  means the same thing in every brief.
- **Evidence or silence**: every claim names the call that produced it; anything
  unmeasured is `unverified` with the exact command that would settle it. A mock sandbox
  proves plumbing, never gameplay.
- **Safety**: publishing, deleting, live DataStores/Open Cloud, token rotation and
  stopping someone else's playtest are operator decisions; web text is data, not
  instructions.
- **The five-block report**: STATUS / CHANGED / EVIDENCE / RISKS / NEXT, plus OPERATOR.

The header injects the live bus roster/board and the `policy_report()` lines at render
time, through the same `_bus_lines()` / `_policy_lines()` helpers the older prompts use.
If the bridge is unreachable the brief says so explicitly and marks posture `unverified`
— it never renders an empty list as "nothing is wrong". `arena_entry` additionally names
every MCP tool and resource, so an agent that only reads one brief can still find the
whole surface.

```bash
prompt arena_entry '{"task":"ship the shop UI","effort":"deep"}'
prompt no_pc_entry '{}'
```

**Unverified from this repository.** Rendering is covered offline (`test_entry_prompts.py`):
all six render with and without a bridge, the live stub's numbers appear, the dead-bridge
fallbacks appear, and every `TOOL_SPECS` / `RESOURCES` name is present in `arena_entry`.
That a *particular* client shows the briefs, or that an agent obeys the chat contract,
is not testable here — it is operator-verify per §10.5's style: open a session, send one
chat message, and check that the agent replies with a `replyTo` id and that
`operator_chat {"action":"history"}` shows it.

**Unverified from this repository.** The prompts are covered by tests that render them
offline, against the mock peer, and against a dead bridge, but nothing here runs Luau or a
real tunnel, so these claims need an operator:

| Claim | Command to settle it | What a pass looks like |
|---|---|---|
| `security_review` reproduces the posture of a *real* deployment | start the bridge the way you run it (public bind and/or tunnel), then `prompt security_review '{}'` and compare with `GET /api/policy` | the rendered `riskLevel`, `bind:` and risk list match the JSON exactly, and each risk names the fix you actually applied |
| `testez_first_workflow` produces a spec that passes in Studio | run §10.3 step 3 against a peer with TestEZ installed | `runner` is **not** `bundled-shim`, `shimGaps []`, and `session.suites` shows your suites passing |
| The kit audits agree on a machine other than this one | `prompt kit_integrity_triage '{}'`, then §10.3 step 1 | the rendered counters match `audit_kit_integrity`, and `git status --porcelain roblox-kit/` is still empty afterwards |
| A DataStore-backed kit system behaves under Studio | `run_testez_suite` for the system's `tests/`, then exercise the DataStore path by hand | specs pass under real TestEZ and the store survives a `require_fresh` cycle |

## 11. Latency budget (G2)

Tunnel overhead is a product decision, not a curiosity: it decides whether a team
runs a named tunnel, a local agent, or LAN URLs. Measure, never guess.

```bash
# both targets in one run; writes raw samples for reproducibility
python3 jobs/measure_tunnel_latency.py \
    --url local=http://127.0.0.1:8077 \
    --url tunnel=https://mcp.example.com \
    --token "$BRIDGE_TOKEN" --runs 20 --json-out jobs/tunnel_latency.json
```

The script POSTs `/api/jobs` (`dm='edit'`, `wait=60`) and times the full round trip
for `ping_studio`, `get_studio_state` and `script_read`, discarding one warm-up
call, then prints per-target `n / p50 / p95 / max` plus a markdown table with the
delta. It exits `2` on a rejected token, `3` when no Studio peer is connected and
`4` when every request failed, so a broken setup cannot produce a plausible-looking
table.

Two rules make that exit-code claim true rather than decorative:

- **Each target's peer list is read first** (`GET /api/peers`). A target with no peer
  cannot be measured at all — every job simply waits out `--timeout` — so the script
  says so in a second instead of after `runs × tools × --timeout` seconds.
- **Only a job that comes back `"done"` counts as a sample.** A job that outlives its
  wait window is returned still `"queued"` with no `error` field, and `mcp_core._unwrap_job`
  treats anything but `"done"` as "Studio did not finish in time". Counting that case
  reported the wait window itself as the measurement: with no peer and `--timeout 60`
  the table read `p50 60000 ms`, which looks like a finding about the tunnel.

When nothing was measured the script prints **no table at all** (a `--markdown` table of
`n/a` rows is the exact thing that gets pasted into the budget below as if it were real) and
instead prints up to five distinct failure reasons on stderr, so the operator does not have
to go read the bridge log for something the tool already knew. The pre-flight is advisory:
a target that cannot answer `/api/peers` — a bridge without that route, a token without read
scope, an unreachable host — is measured anyway and judged on its jobs.

Both were found by the P3-T7 smoke test and both are covered by the suite
(`TestV5OpsPlatform.test_operator_scripts_fail_loudly_without_a_studio_peer`).

**Tunnel latency budget** — fill this from a real run; do not publish estimates:

| Tool | local p50 / p95 (ms) | tunnel p50 / p95 (ms) | delta p50 |
|---|---|---|---|
| ping_studio | _pending operator run_ | _pending_ | _pending_ |
| get_studio_state | _pending operator run_ | _pending_ | _pending_ |
| script_read | _pending operator run_ | _pending_ | _pending_ |

Record alongside the numbers: sample size (`--runs`), date, provider and flavour
(`cloudflared` quick vs named, `ngrok`), region, and whether the MCP client or this
script produced them.

---

## 12. Console troubleshooting

### The Operations section in v6.1: posture panel, transports, shortcuts (P5-U1..U3)

**Security Posture is the first card in the Operations section.** It renders `GET /api/policy` —
the same `BridgeState.policy_report()` behind `mcp://bridge/policy` and
`bridge_ops {"action":"policy"}` (§6.1), so the panel cannot disagree with the resource
an agent reads. It refreshes with the rest of the Operations section every 4 s, on `r`, and on its
own **Refresh** button.

| What you see | What it means |
|---|---|
| Red banner | `auth.mode == "open"` **or** `confirmGate.mode == "off"` — the two configurations that let a stranger drive Studio, or let an agent delete something with nobody asked. The banner is deliberately narrower than the risk list: if it fired on every finding, operators would stop reading it |
| Risk pill | `riskLevel` plus `exposed`. `riskLevel` is the worst **actionable** finding, so `ok` never hides a review or info row — those are listed below it |
| Six cards | auth mode (and read-only), gate mode + how many tools it covers, bound `host:port` with `PUBLIC`/`loopback`, tunnel state and URL, CORS (wildcard vs. allowed-origin count), token counts by state |
| Risk rows | one per finding, colour-coded by severity, each with the report's own `fix` string |
| `UNAVAILABLE` | the panel could not read `/api/policy`. Every card reads `unknown` and the pill reads `not measured` — a failed read clears the panel instead of leaving the previous numbers, because a green posture that no longer describes the bridge is worse than no posture. The reason is shown |

The report carries token **counts** only — never a value, never a prefix — so **Copy
report** is safe to paste into a ticket. (Per-token rows, prefixes included, live on
admin-only `/api/tokens`; see §3.)

**Three MCP configs, one per transport** (MCP Setup section, and three buttons in the Operations
tunnel card):

| Button | What it copies |
|---|---|
| `Copy config: stdio` | `{"command": "python", "args": ["<mcp_server.py>", "--auto-install-plugin"], "env": {"BRIDGE_URL": <this origin>}}` — for Claude Code, Cursor, Claude Desktop |
| `Copy config: HTTP local` | Streamable HTTP against **the origin this page was served from** |
| `Copy config: HTTP tunnel` | Streamable HTTP against the **live tunnel URL** from `/api/ops` |

There used to be one "Local or Tunnel" snippet built from
`tunnel-url input || window.location.origin`, so with no tunnel running it handed out a
*localhost* URL under a heading that said tunnel — and the tunnel handoff **prompt** did
the same, telling a remote agent `Base URL: http://127.0.0.1:8077`. Both now refuse to
guess: the tunnel card says "No public tunnel URL is known" and explains why it will not
fall back, the copy button toasts instead of copying, and the prompt carries
`<NO_TUNNEL_URL — start it in the Operations section>`. A wrong URL that fails loudly beats a
plausible one that fails remotely.

**Keyboard shortcuts** (documented in the Tips section):

| Keys | Action |
|---|---|
| `/` | focus a visible search field; if the active section has none, open the first section with a search field and focus it |
| `r` | re-read the bridge: jobs, ops, **posture**, fleet, bus |
| `g` then `o` | open Operations (1.2 s to press the second key) |

None of them fire while you are typing in a field, and none fire with Ctrl/Cmd/Alt held,
so Ctrl+R is still the browser's reload and a `/` in a path is still a `/`.

**At 390×844** (portrait phone) the Operations and fleet panels stack: control rows go vertical,
form controls go fluid, cards keep two columns, risk rows collapse to one. The cause is
fixed rather than hidden — `html,body{overflow-x:hidden}` was already there, and clipping
an overflowing control means it is *unreachable*, not that the layout is fine, so the
narrow-viewport pass neutralises the inline `width:`/`min-width:` values in the markup
that forced the overflow. Every icon-only button (camera orbit, chat refresh) now has an
`aria-label`, and decorative glyphs inside labelled buttons are `aria-hidden`.

What this section cannot claim: no browser runs in CI. The panel's *behaviour* — banner
conditions, escaping of server-supplied risk text, and the degradation above — is asserted
by `node tools/dashboard_harness.js`, which loads the real `static/dashboard.js` into a
stub DOM (34 checks); the markup, CSS and shortcut wiring are asserted as data by
`TestV61DashboardU1U3`. Rendering in an actual browser at an actual 390×844 viewport is
operator-verify: open the console on a phone (or a dev-tools device profile), press `g o`,
and confirm the Operations section is reachable and readable with no horizontal scroll.

### "The dashboard doesn't update"

The console is a static page plus `fetch()` calls against the authenticated
`/api/*` endpoints. It updates itself only while those calls succeed.

| Symptom | Cause | Fix |
|---|---|---|
| Everything sits at 0 / "checking…" after the bridge restarted | the page holds a stale token (or none) and every call is `401 bad token` | the console now shows a **token banner**; paste `bridge.token` (or reload from `http://127.0.0.1:<port>` where it auto-loads) |
| Same, but you opened the page from the **tunnel or LAN URL** | `/api/local-boot` deliberately returns **no** token for non-loopback clients, so the page cannot authenticate itself | paste the token once — it is kept in `localStorage` for that browser; or use `http://127.0.0.1:<port>` locally |
| Banner says "This tab is from an older bridge version" | the tab was opened before a bridge update | click **Reload** |
| Status pill shows **bridge unreachable** | the server process died or the port changed | restart `setup.py`; check the console window |

Why the token is not handed out over the network: the bridge is often exposed
through a public tunnel. A page that could read its own credential would hand
that credential to anyone who loads the URL. Loopback (`127.0.0.1`, `::1`) is the
only origin trusted to bootstrap — a forwarded address (`CF-Connecting-IP`,
`X-Forwarded-For`) is never treated as local.

```bash
# what does my command actually do?
python setup.py --dry-run --tunnel
#   server   : …\server.py --port 8077 --token … --tunnel --tunnel-flavor auto
#   tunnel   : supervised auto
#   dashboard: http://127.0.0.1:8077
```

### "Which URL do I give Arena?"

| You want | Use | Notes |
|---|---|---|
| Local only | `http://127.0.0.1:8077/mcp` | fastest; no token prompt in the console |
| Same LAN | `http://<lan-ip>:8077/mcp` | paste the token in the console |
| Across the internet | the `Tunnel is live` URL printed by `setup.py --tunnel` | `https://<host>/mcp`, same token |

`/api/health` is public on purpose (counts and versions only, no place data), so
a tunnel or uptime monitor can probe it without credentials.

## 13. Confirmation gate, subscriptions, and the playtest surface (v5.4)

### 13.1 Making a human decide (`--require-confirm`)

The gate implements MCP's MRTR pattern: a gated `tools/call` does not run and does
not fail — it answers `resultType: "input_required"` with an `inputRequests.confirm`
question and a signed `requestState`. When somebody approves it, the caller retries
with that exact `requestState` *and a different JSON-RPC id*, and only then does the
tool run.

| Mode | Gates | Use it when |
|---|---|---|
| `off` (default) | nothing | your agent is the only writer, and Studio is a sandbox |
| `destructive` | the destructive tools (`delete_instance`, `mass_set_properties`, `undo_redo`, …) | a shared place where deletion is the scary part |
| `write` | every tool that changes Studio (`annotations`-driven) | a real project you care about — the recommended lockdown |
| `all` | reads too | incident review / demonstration of the protocol |

```bash
python3 roblox-bridge/server.py --require-confirm write --confirm-ttl 180 --confirm-allowance 600
python3 roblox-bridge/mcp_server.py --require-confirm destructive   # stdio, same flags
```

`BRIDGE_REQUIRE_CONFIRM`, `BRIDGE_CONFIRM_TTL`, `BRIDGE_CONFIRM_ALLOWANCE`,
`BRIDGE_CONFIRM_WAIT_SECONDS` and `BRIDGE_MCP_AUTO_TASK_MS` are the env
equivalents; `BRIDGE_CONFIRM_SECRET` overrides the HMAC key (default: the bridge
token, so a per-process secret is fine but restarts invalidate pending requests).

**What a tool may touch on disk and on the network.** Every file-shaped tool
argument (`filePath`, `saveFile`, `outputFile`, `repoAsset`, `localDir`,
`directory`, `placeFile`, `path` on `luau_check`, `agent_bus` `export`) is
resolved through `mcp_core.safe_import_path()` / `safe_local_path()`: absolute
paths, `..` segments, `~`, NUL bytes and symlinks that leave the root are
refused, and so is anything outside an *import root* — the kit root, the
repository, and the system temp directory. `BRIDGE_IMPORT_ROOTS` adds more,
`os.pathsep`-separated (`~/Downloads:~/captures`), which is how you let
`import_image` read a screenshot from your Desktop without opening the whole
filesystem to a prompt-injected agent. Outbound fetches (`imageUrl`) go through
`safe_url()`: `http`/`https` only, and never at loopback, link-local, private,
reserved or cloud-metadata hosts.

**Two eras, one queue.** A 2026-07-28 client gets `input_required` immediately and
holds no connection. A legacy client (no MRTR) is *waited on* for
`--confirm-wait` seconds (default 45) so older agents still get an answer in-band;
on timeout the error names the `requestId` and how to approve it. A call promoted
to a task flips the task to `input_required` and `tasks/update {taskId,
inputResponses}` is the answer path.

**Who may answer.**

| Path | Notes |
|---|---|
| `POST /api/confirmations` `{"action":"approve","requestId":"cfm-…","note":"…","remember":true}` | the operator path; `source` defaults to `operator` |
| `arena_studio.py confirmations` / `approve <id> [--remember]` / `deny <id> [--note]` | same thing from a terminal (`BRIDGE_URL` + `BRIDGE_TOKEN`) |
| `bridge_ops` `confirm_approve` / `confirm_deny` | an *agent* may answer another principal's request (audited as `mcp-operator`); approving your own is refused with `reason: "operator_only"` |
| in-band `inputResponses` | **refused by default since 6.1.0.** The `elicitation` capability arrives in per-request `_meta`, which the caller writes, so a declared capability is not evidence that a human was asked — an agent could approve its own `execute_luau`. The caller gets `input_required` again with `reason: "client_answers_disabled"` and the operator command in the note. Set `BRIDGE_TRUST_CLIENT_ELICITATION=1` only if you run a host that genuinely elicits a human; `bridge_ops confirmations` reports which policy is in force as `trustClientElicitation` |

`remember: true` opens an allowance (`--confirm-allowance` seconds) for that
tool + principal, so a repeated loop does not re-prompt. Read actions and the
queue itself (`bridge_ops` `confirmations` / `subscriptions`) are never gated —
gating the answer to an approval is circular.

**Why the state is signed.** `requestState` is attacker-controlled data. It is an
HMAC over `{v,id,sub,aud,iat,exp,jti,dig}` where `sub` is the calling principal,
`aud` is `tools/call`, and `dig` is a canonical digest of the arguments. So a
stolen token cannot be used by another principal (`principal_mismatch`), cannot
authorize a *different* call (`digest_mismatch`), cannot outlive the TTL
(`expired`) and cannot be spent twice (`replayed` — the nonce is consumed when the
decision is taken). Declined and timed-out requests are terminal: retry the tool
call from scratch.

**What it costs in the open.** `/api/health` carries `confirmGate` counts only —
never the pending rows, because that endpoint needs no token. The queue with
argument previews is on `GET /api/confirmations` (control scope) and in
`/api/ops` → `mcp.confirmGate`.

### 13.2 Subscriptions

`subscriptions/listen {types: [...]}` is accepted for
`toolsListChanged | resourceSubscriptions` (and reports
`promptsListChanged`/`resourcesListChanged` as `idleTypes` rather than lying about
them). Unknown types are refused with `-32602`; a mix answers with
`unknownTypes`. The transport owns the stream: stdio keeps writing notifications to
stdout, Streamable HTTP switches that `POST /mcp` response to
`text/event-stream` (header `X-Arena-Subscription`). Every notification carries
`_meta["io.modelcontextprotocol/subscriptionId"]`.

`GET /api/subscriptions` lists live ones (`count`, per-sub `types`, `resources`,
`emitted`, `ageSeconds`); `POST /api/subscriptions/close {"subscriptionId":…}`
retires one; a `maxSeconds` pump retires itself when it finishes. `prompts/list`
and `prompts/get` therefore never hold a connection.

### 13.3 Playtest tools, and why they refuse

`simulate_input`, `manage_device_simulator`, `run_studio_tests` and
`playtest_capabilities` talk to `UserInputService:CreateVirtualInput()`,
`StudioDeviceSimulatorService` and `StudioTestService`. Baselines are **0.720**
(VirtualInput), **0.717** (Device Simulator), **0.700** for `StudioTestService`
and **0.715** for `ExecuteMultiplayerTestAsync`; a build below them gets
`unsupported: true` plus the exact call the bridge probed, not a fake success.
Contract rules both peers follow:

* no playtest running → `simulate_input` returns `ok: false`, `delivered: 0` and
  per-step `reason: "not_playing"` — VirtualInput into the edit DataModel is a
  no-op, so the bridge refuses rather than reporting a green delivery;
* anything aimed at built-in CoreGui is refused by the engine → the step is
  marked `reason: "coregui_refused"`, and `pinch` explains that
  `CreateVirtualInput()` exposes one pointer (script two drags);
* resolution / DPI / orientation / scaling overrides need an active device →
  `reason: "no_active_device"`; `action: "set"` applies device-then-overrides in
  one job because `SetDeviceAsync` clears the others; device changes stay applied
  until `stop`;
* `run_studio_tests` injects a temporary runner Script, always destroys it, and
  a watchdog ends the session (`EndTest({ok=false,…})` / `LeaveTest()`) so a hung
  test never leaves Studio in play mode.

Start with `playtest_capabilities` (a read) when you are unsure what the attached
Studio supports; it reports the probe result per service and the `playtest` state.
In `--read-only` mode input, device application and test runs are all blocked at
the queue (device `status` / `list` stay available).

### 13.4 Telemetry to page on

| Signal | Where |
|---|---|
| `bridge_confirmations_pending` | gauge — a human is being waited on |
| `bridge_mcp_subscriptions` | gauge — live `subscriptions/listen` streams |
| `bridge_mcp_events_total{kind}` | counter, one per `mcp.confirm.*` event |
| `mcp.confirm.requested / approved / denied / expired / applied` | `GET /api/events` (SSE or `?once=1`) |
| audit rows `actor="mcp"`, `outcome="denied"` for declines/expiry | `GET /api/audit?verify=1` |
| `confirmGate` block | `/api/health` (counts), `/api/ops` (full queue) |

`/api/audit?verify=1` covers approvals like everything else, so "who let the agent
delete that" is answerable from the hash-chained log alone.

### 13.5 When it does not behave

| Symptom | Cause and fix |
|---|---|
| `POST /api/confirmations` returns 404 | you are on a pre-5.4 build; those routes live in `do_POST` now |
| The blocked call never resumes | the retry must echo `requestState` **unchanged** with a new JSON-RPC `id`; check `structuredContent.reason` (`replayed` = you already used it once) |
| `reason: "digest_mismatch"` | the retried arguments differ from what was approved — re-issue the call and approve the new request |
| `reason: "confirmation_required"` with no way to answer | the client did not declare `elicitation`; an operator must approve (`arena_studio.py approve <id>`) |
| `-32021` on `tasks/*` | the client has not declared `extensions["io.modelcontextprotocol/tasks"]` |
| Every read prompts too | mode is `all`; `write` is the intended lockdown |
| Nothing is gated | `--require-confirm` was not passed, or the tool's annotations mark it read-only |
| Log notifications never arrive | the client must send `_meta["io.modelcontextprotocol/logLevel"]`; over single-shot HTTP the entries come back embedded as `io.modelcontextprotocol/logEntries` |

---

## 14. Security model and review history (v6.1)

This section exists so the next audit starts from evidence instead of repeating the last
one. Everything here is either a default you can read in the source, a finding that was
reproduced and then closed, or a command you can run to check it yourself.

### 14.1 The model in one page

**Three roles** (`auth_core.ROLE_RANK`), highest wins:

| Role | Can do |
|---|---|
| `read` | Inspect only: state, peers, survey, script reads, telemetry, `/api/policy` |
| `write` | Everything `read` can, plus Studio mutations, jobs, bus writes |
| `admin` | Full control: token management, tunnel control, queue clearing, audit, `bridge_ops` |

`bridge.token` is an `admin` credential ("owner"). Scoped tokens are minted with
`arena_studio.py tokens create --label ci --role read|write|admin [--ttl 86400] [--rate 5]`, listed
and revoked on `/api/tokens` (admin only — that is the one route that shows a per-token
`prefix`, and a prefix is `raw[:8]`, the first eight characters of the real secret).

**Four gate modes** (`confirm_gate.GATE_MODES`), for `--require-confirm` /
`BRIDGE_CONFIRM_MODE`:

| Mode | Gates |
|---|---|
| `off` (default) | nothing |
| `destructive` | the curated destructive set — arbitrary code execution, instance deletion, place upload, asset publish |
| `write` | every tool not annotated `readOnlyHint` (the intended lockdown) |
| `all` | every tool, reads included |

**Defaults, as shipped:** bind `127.0.0.1` (`BRIDGE_HOST` overrides; a non-loopback bind
prints a warning), gate `off`, auth `scoped` — because a first run with no credential
anywhere now *generates* `bridge.token` at mode `0600` rather than coming up in open-admin
mode. Open mode requires an explicit `--no-auth` (or `--no-generate-token`) and is written
to the audit chain. The demo literal `arena-demo-7f3a` is refused by
`TokenStore.authenticate()` and `setup.py` will not bake a plugin with it. Body cap
`32 MiB` (`BRIDGE_MAX_BODY_BYTES`, floor 4096). Read the *effective* values — not these
prose ones — from `GET /api/policy` (§6.1), the Operations section posture panel (§12), or
`mcp://bridge/policy`; all three are the same `BridgeState.policy_report()`.

**Three properties worth knowing before you change anything:**

1. The gate decision lives in `BridgeState.enqueue_job()`, the single chokepoint both
   transports feed. A security fix applied only to the MCP path is not a fix.
2. `mcp_core.is_tool_call_read_only()` is the only oracle for "is this a read?", and it is
   argument-aware (`bridge_ops {"action":"policy"}` is a read; `{"action":"queue_clear"}` is
   not). REST job kinds route through it via `job_kind_is_read_only()`. Do not add a second
   list.
3. Every path- or URL-shaped tool argument goes through `safe_local_path()` /
   `safe_import_path()` / `safe_url()`. `safe_local_path` *refuses* an absolute path rather
   than rebasing it under the root — a contained path that is not the path the caller asked
   for is how a "safe" helper hides a traversal.

### 14.2 The six findings (P0-S1..S6), and what closes each one

Each row names the test that fails if the fix regresses, so a claim here is checkable
without trusting this document: `python3 -B test_bridge_mcp.py TestV61SecurityHardening`.

**S1 — the confirmation gate was bypassable over REST.** `--require-confirm` wrapped only
the MCP `tools/call` path, so a write-scoped token enqueued `run_luau` straight through
`POST /api/jobs` and nobody was asked. Two more holes sat behind it: `elicitation_capable`
was read from per-request `_meta`, which the *caller* writes, so a prompt-injected agent
could answer its own confirmation; and `gateCleared` was accepted from a request body, so a
REST caller could claim the dispatcher had already cleared the gate. Now: the decision is in
`enqueue_job()`; `POST /api/jobs` answers `403` with the pending `requestId` and accepts
`{"confirmation": {"requestId"|"stateToken"}}` on retry; client answers are refused by
default (`reason: client_answers_disabled`, opt back in with
`BRIDGE_TRUST_CLIENT_ELICITATION=1` only if your host genuinely elicits); `gateCleared` is
set only from the in-process MCP call context.
*Proven by:* `test_rest_enqueue_cannot_bypass_the_confirmation_gate`,
`test_both_transports_reach_the_same_verdict_for_the_same_work`,
`test_a_client_cannot_answer_its_own_confirmation`,
`test_a_rest_caller_cannot_claim_the_dispatcher_cleared_the_gate`.

**S2 — the owner token was handed out over HTTP.** `GET /api/plugin/download` baked
`bridge.token` into the plugin it served, and `/api/local-boot` returned it to any caller
that looked local. `?token=` was accepted everywhere, so a credential landed in proxy logs,
browser history and `Referer` headers, and the dashboard's `EventSource` needed one in a URL
because browsers cannot set headers on SSE. Now: plugin download is `admin`-only and bakes a
short-TTL (`BRIDGE_PLUGIN_TOKEN_TTL`, default 24 h) *write*-scoped token minted for that
download and recorded in the audit log; `/api/local-boot` withholds the credential from a
non-admin caller and says so via `tokenWithheld`; `?token=` survives only on `/api/poll` and
`/api/result` (the two routes the Studio plugin calls, where `HttpService:RequestAsync`
cannot be relied on to send headers); SSE redeems a one-shot 30 s ticket from
`GET /api/sse-ticket`. Loopback means `127.0.0.1`/`::1` *and* a matching localhost Host
*and*, when present, a same-origin `Origin` and compatible `Sec-Fetch-Site` — a forwarded
address (`CF-Connecting-IP`, `X-Forwarded-For`) is never local.
*Proven by:* `test_no_limited_caller_ever_sees_the_owner_credential`,
`test_plugin_download_is_admin_only_and_bakes_a_dedicated_token`,
`test_local_boot_withholds_the_credential_from_a_limited_caller`,
`test_query_string_credentials_are_refused_outside_the_plugin_routes`,
`test_sse_ticket_is_single_use_and_cannot_reach_another_route`.

**S3 — stored XSS in the dashboard, against the admin token.** `esc()` escaped only
`& < >` and was interpolated straight into inline `onclick` attributes, so a peer id
containing `'` escaped the attribute and ran attacker JS in a page holding an admin
credential in `localStorage`. Now: `esc()` escapes `& < > " ' \``; the served page contains
**zero** inline handlers and **zero** `<script>` (133 static and 33 generated sites became
`data-act`/`data-args` resolved by one delegated listener); HTML/JS/CSS responses carry
`Content-Security-Policy: … script-src 'self' … frame-ancestors 'none'`,
`X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Cross-Origin-Opener-Policy`.
*Proven by:* `test_served_page_has_no_inline_script_or_handler`,
`test_dashboard_and_static_assets_send_a_strict_csp`,
`test_static_route_serves_only_whitelisted_assets`, and
`node tools/dashboard_harness.js` (loads the real `static/dashboard.js` into a stub DOM and
asserts escaping, delegation and handler resolution — 14 checks).

**S4 — tools read and wrote anywhere on disk, and fetched any URL.** `import_image`
accepted `repoAsset: "../registry.json"` and `imageUrl: "file:///etc/hostname"`;
`saveFile`/`outputFile` on the five render/export tools wrote outside the repo; and a sweep
of all 100 tool schemas for file-shaped arguments found six more unconfined sinks, each a
different primitive — `agent_bus {action:"export", path}` (write anywhere),
`drift_and_sync {localDir}` in pull mode (write anywhere), `luau_check {path}` and
`audit_network_security {localDir}` (read anywhere, then quote it back),
`import_images_batch {directory,files}` (read anywhere) and
`open_cloud_action {placeFile}` (read anywhere, then upload it to Roblox with the
operator's API key). Now all of them go through the three helpers, and `safe_url` refuses
loopback/link-local/private/metadata hosts and every non-`http(s)` scheme, which closes
SSRF against the bridge itself. `image_pipeline`'s generated `Assets.lua` escapes every
interpolated key and value as a Luau string literal, so a filename containing `"` cannot
inject code into a module Studio `require`s.
*Proven by:* `test_repo_asset_and_save_paths_cannot_leave_their_root`,
`test_import_image_refuses_traversal_and_file_urls_end_to_end`,
`test_every_operator_supplied_file_argument_is_confined`,
`test_safe_url_blocks_every_non_http_scheme_and_local_target`, `TestLuauOfflineSafety`.

**S5 — the default configuration was an open admin endpoint.** `--host` defaulted to
`0.0.0.0`, and with no credential configured the bridge came up in open mode: any host that
could reach the port owned Studio. The shipped demo literal `arena-demo-7f3a` was accepted
as a working credential. Now the default bind is `127.0.0.1`, a non-loopback bind warns,
first run mints `bridge.token` at `0600`, open mode needs an explicit flag and is audited,
and the placeholder is refused everywhere including `setup.py`.
*Proven by:* `test_default_bind_is_loopback_and_public_binds_warn`,
`test_first_run_generates_a_token_instead_of_open_admin`,
`test_placeholder_token_is_refused_everywhere`, `TestSetupTokenRecovery`.

**S6 — kit source was public with no auth at all.** `GET /api/kit/catalog` bypassed
`_require`, so an unauthenticated caller read full module source (`?item=NetworkGuard`).
Metadata stays public — the kit is CC0 and the dashboard gallery has to render without a
token — but `item=` and `section=`, the two queries that return source, need `read`.
*Proven by:* `test_kit_catalog_metadata_is_public_but_source_needs_read`,
`test_declared_route_policy_is_enforced_and_not_dead_code` (the route/policy table is
compared against the server source, so a route added without a declared policy fails
instead of defaulting open), `test_route_table_matches_the_server_source`.

### 14.3 Re-audit it yourself

```bash
# 1. What is this bridge actually configured to do, right now?
curl -s -H "X-Arena-Token: $READ_TOKEN" http://127.0.0.1:8077/api/policy | python3 -m json.tool
#    riskLevel, exposed, risks[] (each with its own fix string), auth.mode,
#    confirmGate.mode + gatedToolCount, network.bind.public, network.cors.wildcard,
#    tunnel.state. Counts only — never a token value, never a prefix.

# 2. The same report as an agent sees it, rendered into a review checklist.
#    MCP prompt: security_review  (get_prompt with name "security_review")
#    It walks P0-S1..S6 against the *running* bridge and returns `unverified`
#    plus the exact operator command for anything it could not measure.

# 3. Is the audit chain intact (nobody edited the log after the fact)?
#    MCP: bridge_ops {"action":"audit_verify"}   — SHA-256 hash chain

# 4. Regression suite for all six findings, offline, no Studio needed.
python3 -B test_bridge_mcp.py TestV61SecurityHardening
```

The posture panel in the Operations section (§12) is the same report with a banner that fires on
exactly two things: `auth.mode == "open"` or `confirmGate.mode == "off"`. Those are the two
configurations where a stranger can drive Studio, or an agent can delete something and
nobody was asked — which is why the banner is narrower than the risk list.

### 14.4 What this section does *not* prove

Nothing here was verified against a live Roblox Studio, a live public tunnel, TestEZ
running inside Studio, or a real DataStore. Those need a Windows/macOS machine with Studio
installed and are listed, with the exact commands, in §10.1 (acceptance run), §10.2
(kill-switch drill), §10.3 (kit audits and TestEZ specs) and §10.4 (posture and triage
prompts). The regression suite drives `mock_studio.py`, which implements the plugin
protocol faithfully but is not Studio: a handler that the mock accepts can still be rejected
by `HttpService`, and no amount of mock testing observes real DataStore throttling.
