# Tunnel engineering: what the bridge runs, what it can carry, and how it knows

_Applies to bridge `8.6.5`._ Companion to [OPS.md](OPS.md) §1 (operator surface)
and [WEB.md](WEB.md) (agent egress policy).

This page is the study note behind the supervisor in `tunnel_manager.py`. It
explains the transport, the provider features the bridge now uses, the limits
that bite MCP clients, and every field you can watch while a tunnel misbehaves.

---

## 1. The mental model: outbound-only

A tunnel inverts the usual direction. Nothing listens on a public port and no
inbound firewall rule is opened. `cloudflared` (or `ngrok`) runs beside the
bridge, dials out to the provider edge, and holds that connection open. A public
request travels browser → provider edge → down the already-open connection →
`http://localhost:8077`.

Consequences that matter when you debug:

| Fact | Why it matters |
|---|---|
| The edge connection is **stateful and long-lived** | "The URL is up" and "the connector is connected" are different questions with different failure modes |
| The provider terminates TLS | `Origin`/`Host` seen by the bridge can differ from what the browser shows (`_is_allowed_origin` handles this) |
| Cloudflare owns routing for named tunnels | `--tunnel-name` is a display label; the hostname → service mapping lives in the dashboard |
| The provider, not the bridge, decides the hostname | Quick tunnels get a random name per run; the bridge must learn it, not invent it |

Default transports (Cloudflare):

- QUIC over **UDP 7844** (fast path; TLS 1.3, post-quantum hybrid key exchange since 2025)
- HTTP/2 over **TCP 7844** when UDP is blocked (`--protocol http2`)
- `--protocol auto` starts with QUIC and falls back. The bridge does the same
  automatically and logs `falling back to --protocol http2` when it happens.

---

## 2. Quick Tunnel vs named tunnel: the limits that matter

Cloudflare documents its Quick Tunnel (TryCloudflare) limits plainly, and they
decide whether an MCP client can work at all:

| Limit | Quick Tunnel | Named tunnel |
|---|---|---|
| Server-Sent Events | **not supported** (edge buffers `text/event-stream`) | supported |
| In-flight requests | **200**, extra requests get HTTP `429` | provider capacity |
| Hostname | random `*.trycloudflare.com`, new on every run | your hostname, stable across restarts |
| Uptime guarantee | none (documented "testing and development only") | provider SLA |
| Account needed | no | Cloudflare account + a domain on Cloudflare |
| Connector connections | one | four, across regions |

That SSE row is not academic for this bridge. MCP Streamable HTTP responses may
be `text/event-stream`, and the bridge also serves `/api/events`, chat live
updates and `subscriptions/listen` as SSE. Through a Quick Tunnel those endpoints
open and then sit silent: the request never errors, it just never streams.

So the rule is:

- **Quick tunnel** for a smoke test, a demo, or plain request/response MCP calls.
- **Named tunnel** for anything an agent depends on, and for every streaming feature.

The bridge now states this instead of leaving you to discover it:
`GET /api/tunnel` carries `quickTunnel`, a `limits` block (`sse`,
`maxInFlightRequests`, `stableHostname`, `uptimeGuarantee`, `documented`), and a
`warnings` array. The tunnel doctor adds a `tunnelLimits` check with the same
facts, `setup.py --tunnel` prints a note the first time a Quick Tunnel goes live,
and the Operations panel shows the first warning beside the URL.

### Named-tunnel setup (stable endpoint)

```bash
cloudflared tunnel token arena-studio        # copy the token value, not the UUID
python3 setup.py --tunnel --tunnel-token "$CF_TOKEN" --tunnel-name mcp.example.com
```

`mcp.example.com` above stands in for a hostname you have routed; the launcher
refuses `example.com`/`yourdomain.com` outright, because a name without a
Public Hostname route can never pass the public health check.

On Windows, `tools/start_named_tunnel.ps1` does the same thing in one step and
checks the mistakes that look like provider failures: it validates the token
shape (a tunnel UUID pasted as the token is the classic one), strips a pasted
`https://` from the hostname, refuses placeholders and names with no dot, warns
when the hostname does not resolve yet, refuses to start when another bridge
already answers on the port, and then runs `setup.py --tunnel --tunnel-name`
with the token in `TUNNEL_TOKEN` so it never reaches argv.

```powershell
# roblox-bridge\tools\start_named_tunnel.ps1
# edit the $Token line (or leave the placeholder to be prompted), then:
.\tools\start_named_tunnel.ps1
.\tools\start_named_tunnel.ps1 -Hostname mcp.mygame.dev -Protocol http2   # UDP 7844 blocked
.\tools\start_named_tunnel.ps1 -DryRun
```

The composed command is `cloudflared tunnel --no-autoupdate --metrics … run --token …`.
`--url` is a quick-tunnel flag and is never added to a named connector.

### No domain, and the Quick Tunnel is not carrying the traffic

A named tunnel needs a hostname in a zone you control, so "no domain" rules it
out. The Quick Tunnel fills that gap only for plain request/response and only
while it is lucky: no SSE, a new name on every run, provisioning rate limits.
Three paths work without buying a domain.

| Path | Hostname you get | Stable across restarts | SSE | Who runs it |
|---|---|---|---|---|
| ngrok free dev domain | `your-name.ngrok-free.app` (assigned to the account, reused automatically) | yes | yes | the bridge (`--tunnel-flavor ngrok`) |
| Tailscale Funnel | `<machine>.<tailnet>.ts.net` | yes | yes | you (`tailscale funnel`), bridge reports it |
| Cloudflare Quick Tunnel | random `*.trycloudflare.com` | no | no | the bridge |

**ngrok, the managed path** (fewest moving parts, and the supervisor restarts
the connector and re-reads the URL like it does for cloudflared):

```powershell
winget install --id ngrok.ngrok          # or https://ngrok.com/download
ngrok config add-authtoken <token>       # dashboard.ngrok.com -> Your Authtoken, once per machine
cd roblox-bridge
python setup.py --tunnel --tunnel-flavor ngrok
```

The free plan includes exactly one dev domain; `ngrok http` reuses it every run,
so the MCP URL survives restarts. Quotas: 1 GB out and 20,000 requests a month,
3 online endpoints, 4,000 requests/min. A browser opening the Control Center
also meets ngrok's interstitial page once per domain per 7 days (click Visit);
API traffic, including MCP, is not affected. Without `ngrok config
add-authtoken` the child exits with `ERR_NGROK_4018` and `/api/tunnel` shows
`state=error` with that line in `logTail`.

**Tailscale Funnel, the unmanaged path** (free on every Tailscale plan, no
domain, TLS terminated on your machine):

```powershell
winget install Tailscale.Tailscale        # sign in; enable HTTPS certs and Funnel in the admin console
cd roblox-bridge
python setup.py --public-url https://<machine>.<tailnet>.ts.net
# in another window:
tailscale funnel 8077
```

Funnel listens only on 443/8443/10000 and only over TLS, needs MagicDNS plus the
`funnel` node attribute (the CLI offers to add it), and public DNS can take ten
minutes on a fresh tailnet. `--public-url` is report-only: the bridge publishes
the URL as given and does not health-gate it, so verify it yourself with
`Invoke-RestMethod https://<machine>.<tailnet>.ts.net/api/health`.

**If the Quick Tunnel worked before and now fails right after a named-tunnel
attempt**, look for `%USERPROFILE%\.cloudflared\config.yaml` (Linux/macOS:
`~/.cloudflared/config.yaml`). Cloudflare documents that a config file makes
quick tunnels stop working; rename it (the named tunnel does not need it, its
token carries the routing) and retry. The same symptom appears when UDP 7844 is
blocked: `--tunnel-protocol http2` is the
fallback, and if that is blocked too, no Cloudflare path works from that network
and ngrok or Funnel is the answer.

**One failure no tunnel fixes:** a client whose egress is an allowlist
(`CONNECT.md` §5 — an Arena sandbox that may only reach GitHub/PyPI/npm) fails
at the TLS ClientHello for `*.trycloudflare.com`, `*.ngrok-free.app` and
`*.ts.net` alike. If that is where the request comes from, use the GitHub relay
(`gh_relay.py`) or the virtual Studio (`sandbox_up.py`) instead of a tunnel.

---

## 3. The child's own metrics channel (what changed, and why)

`cloudflared` starts an HTTP server on `--metrics <ip:port>` (default: the first
free port in `20241`–`20245`). Three routes on it are structured truth:

```bash
curl -s http://127.0.0.1:20241/ready
# 200 {"status":200,"readyConnections":4,"connectorId":"…"}
# 503 {"status":503,"readyConnections":0,…}   while unconnected

curl -s http://127.0.0.1:20241/quicktunnel
# {"hostname":"quiet-marble-otter.trycloudflare.com"}   ("" until assigned)

curl -s http://127.0.0.1:20241/metrics
# Prometheus text: cloudflared_tunnel_ha_connections, cloudflared_tunnel_server_locations,
# quic_client_latest_rtt{conn_index}, quic_client_lost_packets{reason}, …
```

Before this, the supervisor inferred both facts from log text: it counted
`Registered tunnel connection` lines and scraped the printed URL with a regex.
That works until the provider rewords a message, changes a log format, or the
line is buffered. The failure looks identical to a dead tunnel.

Now the supervisor pins a loopback metrics port for each child and reads:

| Field in `/api/tunnel` | Source | Meaning |
|---|---|---|
| `metrics.ready` | `/ready` | connector reports at least one live edge connection |
| `metrics.readyConnections` | `/ready` | live connections right now (`0` while dialing) |
| `metrics.connectorId` | `/ready` | which connector instance answered |
| `metrics.endpoint` | bridge | the loopback URL it polls, e.g. `http://127.0.0.1:20241` |
| `metrics.polls` / `metrics.failures` | bridge | did the channel answer recently |
| `edgeConnections` + `edgeConnectionsSource` | `/ready` or stdout | `metrics` when the route answered, `stdout` when it did not |

Design rules that keep this safe:

1. The channel is **optional**. If nothing answers, the old stdout path stays in
   charge and the tunnel keeps working. Warnings mention it after three misses.
2. The port is claimed **per child**, so two bridges on one laptop cannot read
   each other's connector (which would mean publishing another bridge's URL).
3. A hostname learned from `/quicktunnel` is only a **candidate**. It still has
   to answer `GET /api/health` on the public URL with `{"ok": true}` and this
   bridge's exact version before it becomes `publicUrl`, is persisted, or appears
   in `urlHistory` or `logTail`.
4. Nothing from the channel reaches the log as-is: unverified hostnames stay
   `[unverified tunnel URL]`.

Turn it off with `BRIDGE_TUNNEL_METRICS=0` (then edge counts come from stdout
only). Polling costs one loopback GET every 2 s.

`ngrok` has an equivalent structured surface the supervisor does not need for
correctness but that is useful by hand: the local agent API at
`http://127.0.0.1:4040/api/tunnels` returns `public_url`, `proto` and connection
counters as JSON (`ngrok` docs, "ngrok Agent API").

---

## 4. Shutdown and restart behaviour

`cloudflared` drains requests on `SIGTERM` and waits up to `--grace-period`
(**default 30 s**) before closing. A supervisor that terminates a child and then
waits would inherit that 30 s, and the previous code killed it after 5 s, so every
restart paid the full kill window.

The bridge now passes `--grace-period 5s` (drain normal in-flight work, keep a
restart responsive). Override with `BRIDGE_TUNNEL_GRACE_PERIOD`, which accepts
`500ms`, `5s`, `30s`, `1m` and falls back to the default on anything else.

On top of that:

- backoff is 1 → 2 → 4 … 30 s with ±25% jitter, so a fleet of bridges does not reconnect in lockstep;
- Cloudflare `429` provisioning failures use a separate 30 → 60 … 300 s cooldown that survives stop/start;
- a child that produces no usable URL inside `BRIDGE_TUNNEL_STARTUP_TIMEOUT` (90 s) or
  `BRIDGE_TUNNEL_STARTUP_URL_TIMEOUT` (180 s) is restarted with the HTTP/2 fallback.

---

## 5. Edge address family and post-quantum

Two provider-side details that look like "the tunnel is broken":

- **`--edge-ip-version`** defaults to `auto` on current cloudflared builds (it was
  `4` earlier). On a dual-stack host that means the resolver may pick IPv6 for the
  edge; an egress firewall that permits only IPv4 to `7844` then stalls.
  Pin it when that is your network: `BRIDGE_TUNNEL_EDGE_IP_VERSION=4`
  (the bridge reports the effective value as `edgeIpVersion`).
- **`--post-quantum`** forces QUIC-only key exchange. It is incompatible with
  `--protocol http2` and fails at startup when combined. `auto` fallback to HTTP/2
  silently drops the post-quantum guarantee, so a PQ requirement means
  `--protocol quic` plus a network that allows UDP 7844.

---

## 6. Capability matrix the bridge reports

`limits.provider` is one of `cloudflare-quick`, `cloudflare-named`, `ngrok`,
`external`. `external` means `--public-url`: the bridge reports and probes that
URL but does not supervise it, so it claims nothing about its transport.

| Feature | cloudflare-quick | cloudflare-named | ngrok | external |
|---|---|---|---|---|
| MCP request/response | yes | yes | yes | provider-dependent |
| MCP SSE stream responses | **no** | yes | yes | unknown |
| `/api/events`, chat live updates | **no** | yes | yes | unknown |
| In-flight request cap | 200 | provider | provider | unknown |
| Hostname survives restart | no | yes | only with a reserved domain | provider-dependent |

Use this table before you hand a URL to a remote agent. A bridge that answers
`/api/health` through a Quick Tunnel is real, and it still cannot stream.

---

## 6.1 Who the public URL actually admits

A tunnel changes reachability, not authorization. Three independent gates stand
between the internet and a Studio write, in this order:

1. **The provider edge.** A named tunnel can sit behind Cloudflare Access (service
   tokens, SSO, IP rules). Quick tunnels cannot: the URL is bearer access for
   anyone who learns it. `--public-url` means the gate is entirely outside the bridge.
2. **The bridge credential.** `server.py --tunnel` refuses to publish without a
   token, every `/mcp` and `/api` route needs one, and origin validation rejects
   cross-site browser requests (`GET /api/policy` shows the effective posture).
3. **The human gate.** `--require-confirm=destructive` (or `all`) makes gated
   write tools wait for an operator answer; Read-Only Inspector mode removes
   write tools entirely.

The doctor checklist in `/api/tunnel` reports all three, so "the tunnel is
online" never gets confused with "this is safe to hand to an agent".

### One bridge per port

A bridge owns exactly one port. On Unix a second bind fails with `EADDRINUSE`; on
Windows the default `SO_REUSEADDR` is a *share* flag, so a second process binds
the same port and then both race for every connection. The symptom is not an
error, it is a report that describes a tunnel you did not configure, because the
process answering is the older one. The bridge now checks `GET /api/health` on
its port before binding and refuses to start, and it asks Windows for an
exclusive listener (`SO_EXCLUSIVEADDRUSE`) with `SO_REUSEADDR` off. A restart a
second after Ctrl+C is still allowed: when nothing answers `/api/health` on the
port, the bind is retried for up to six seconds (the previous listener's
`TIME_WAIT` children) before giving up with `EADDRINUSE` and a message. Check by
hand with `netstat -ano | findstr :8077` (one PID expected) or `Get-Process python`.

## 7. Verification recipes

```bash
# 1. Local bridge first (never debug two layers at once)
curl -s http://127.0.0.1:8077/api/health | python3 -m json.tool | head

# 2. The connector's own view
curl -s http://127.0.0.1:20241/ready
curl -s http://127.0.0.1:20241/quicktunnel
curl -s http://127.0.0.1:20241/metrics | grep -E 'ha_connections|server_locations'

# 3. The bridge's view of the tunnel, with reasons and a doctor checklist
curl -s -H "Authorization: Bearer $BRIDGE_TOKEN" http://127.0.0.1:8077/api/tunnel \
  | python3 -c 'import json,sys; t=json.load(sys.stdin); print(t["state"], t.get("publicUrl")); print(t.get("limits")); [print("-",c["id"],c["status"],c["detail"]) for c in t["doctor"]["checks"]]'

# 4. The public path, from outside
curl -s https://<host>/api/health

# 5. What the tunnel actually costs per Studio call
python3 jobs/measure_tunnel_latency.py --url local=http://127.0.0.1:8077 \
  --url tunnel=https://<host> --token "$BRIDGE_TOKEN" --runs 20
```

`GET /api/tunnel` fields worth knowing while it misbehaves: `state`,
`lastErrorCode`, `remedy`, `nextRetryAt` / `retryInSeconds`, `health.detail`
(why the last probe failed), `health.latency` (rolling p50/p95 over 50 probes),
`urlHistory`, `metrics`, `limits`, `warnings`, `logTail` (secrets and unverified
hosts scrubbed).

---

## 8. Troubleshooting, by symptom

| Symptom | Likely cause | Fix |
|---|---|---|
| `429` while *starting* | Cloudflare throttling quick-tunnel provisioning | leave it running; supervisor backs off 30 → 300 s; named tunnel for a stable endpoint |
| `429` while *serving* | more than 200 in-flight requests on a Quick Tunnel | reduce concurrency or move to a named tunnel; retries cannot beat the cap |
| URL works, MCP streams never arrive | Quick Tunnel buffers `text/event-stream` | named tunnel, or use plain request/response tools |
| `state=online`, no `publicUrl` | named connector with no `--tunnel-name` | pass the hostname (or clear `TUNNEL_TOKEN` for a quick tunnel) |
| Stalled on "Requesting new quick Tunnel…" | provisioning never answered | supervisor restarts and falls back to HTTP/2; check UDP 7844 |
| `502` from the edge | nothing listening, or `localhost` resolved to `::1` while the bridge bound IPv4 only | bridge binds both loopbacks; check `bind` in `/api/health` |
| Edge never connects, logs show QUIC timeouts | UDP 7844 blocked | `--tunnel-protocol http2`, or `BRIDGE_TUNNEL_EDGE_IP_VERSION=4` on IPv4-only egress |
| Quick tunnel misbehaves on a machine that runs named tunnels | a `config.yaml` in `~/.cloudflared` changes ingress | move it aside while using a quick tunnel (documented by Cloudflare) |
| `metrics.failures` climbing | metrics port occupied or blocked | tunnel is unaffected; edge counts fall back to stdout |
| Terminal describes a tunnel you did not configure (for example "named tunnel connected, no hostname" right after you passed `--tunnel-name`) | a second bridge already owns the port. On Windows `SO_REUSEADDR` lets both processes bind and they race for every request, so the probe answers from the older one | the bridge now refuses to start when `/api/health` answers on its port, and Windows binds exclusively. Stop the other process (Ctrl+C in its window) or pass `--port <other>` |
| `--tunnel-flavor ngrok` and the console says `ngrok exited with code 1` while `binary:` shows `cloudflared.EXE` | on this bundle's predecessors an explicit flavor kept its label while the binary fell back to the other provider, so cloudflared was run with ngrok's arguments; the child died and the wrong provider was blamed | update the bridge. A requested flavor is now that binary or `state=unavailable` naming what is installed instead |
| `winget install` succeeded but `ngrok` / `cloudflared` is "not recognized" | winget writes PATH for **new** processes only; the open terminal still has the old copy | open a new PowerShell window (or add the folder to `$env:Path` for that session) and check `ngrok --version` |
| Console says "no public hostname is configured" although `--tunnel-name` was passed | that wording only fits a tunnel with no known hostname; before this bundle it also matched a named tunnel whose URL was merely withheld | update the bridge (fixed), and if it still happens the process answering belongs to another bridge: see the port row above |
| `state=starting` with `urlVerificationPending` forever after `--tunnel-name` | that hostname has no Public Hostname route in Cloudflare (or it is the `mcp.example.com` placeholder) | add the route: Networks, Tunnels, your tunnel, Public Hostname, service `HTTP`, `127.0.0.1:8077` |

Provider-side diagnostics worth knowing: `cloudflared tunnel diag` collects logs,
metrics and system info from a running connector, and
`cloudflared tunnel ready --metrics <addr>` returns exit 0 only when `/ready`
answers 2xx, which is the same signal the bridge polls.

---

## 9. Environment reference

| Variable | Default | Effect |
|---|---|---|
| `BRIDGE_TUNNEL_PROTOCOL` | `auto` | `auto` / `http2` / `quic` edge transport |
| `BRIDGE_TUNNEL_METRICS` | on | `0` disables `--metrics` and the `/ready` + `/quicktunnel` channel |
| `BRIDGE_TUNNEL_GRACE_PERIOD` | `5s` | `--grace-period` passed to cloudflared |
| `BRIDGE_TUNNEL_EDGE_IP_VERSION` | provider default | `4`, `6` or `auto` for `--edge-ip-version` |
| `BRIDGE_TUNNEL_STARTUP_TIMEOUT` | `90` | seconds of silent startup before a restart |
| `BRIDGE_TUNNEL_STARTUP_URL_TIMEOUT` | `180` | seconds without a usable URL before a restart |
| `BRIDGE_TUNNEL_HEALTH_INTERVAL` | `20` | seconds between public `/api/health` probes (2–600) |
| `BRIDGE_TUNNEL_PROBE_ON_CONNECT` | on | `0` skips the post-verification probe loop; the readiness gate always runs |

---

## 10. Sources

- Cloudflare, *Quick Tunnels* (200 in-flight cap, no SSE, no uptime guarantee):
  https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/
- Cloudflare, *Tunnel run parameters* (`--protocol`, `--grace-period`,
  `--metrics`, `--edge-ip-version`, `--post-quantum`, `--retries`):
  https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/cloudflared-parameters/run-parameters/
- Cloudflare, *Tunnel metrics* (metrics port range, Prometheus names, `/ready`):
  https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/monitor-tunnels/metrics/
- Cloudflare, *Tunnel commands* (`cloudflared tunnel diag`, `ready --metrics`):
  https://deepwiki.com/cloudflare/cloudflared/2.1-tunnel-commands
- ngrok, *Agent API* (`/api/tunnels` JSON on `127.0.0.1:4040`):
  https://ngrok.com/docs/agent/api
