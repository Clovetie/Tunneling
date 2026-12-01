# Sandbox without a PC — virtual Studio launcher and the GitHub relay

Two tools, two different problems. Pick by "what is reachable from where", not by
which one sounds newer.

| You want | Use | Needs |
|---|---|---|
| An agent (or CI) to exercise the bridge, bus, auth and job pipeline with **no Roblox install** | `sandbox_up.py` | A Python 3.10+ host. Loopback only. |
| An agent on a **restricted-egress** network to drive a real Studio on someone else's machine | `gh_relay.py` | Push access to one Git remote, and a worker where the bridge *is* reachable. |
| Both, on one machine | `sandbox_up.py up --detach` then `gh_relay.py work` | Nothing else. |

The relay exists because of a hard fact recorded in `CONNECT.md` §5: an Arena
workspace may only reach `github.com`, `api.github.com`, `registry.npmjs.org`,
`pypi.org` and `files.pythonhosted.org`. A tunnel is not on that list, and the
failure looks like `curl exit 35 / SSL_ERROR_SYSCALL` at the TLS ClientHello.
GitHub *is* on the list, so the queue lives on a Git branch.

---

## 1. Virtual Studio — `roblox-bridge/sandbox_up.py`

One command starts `server.py` on loopback with its own token, then attaches the
mock Studio peers from `mock_studio.py`:

```bash
python3 roblox-bridge/sandbox_up.py                    # up, foreground, Ctrl+C stops it
python3 roblox-bridge/sandbox_up.py up --detach --json # up, print the session record, exit
python3 roblox-bridge/sandbox_up.py status             # exit 0 only when a peer is attached
python3 roblox-bridge/sandbox_up.py env                # export BRIDGE_URL / BRIDGE_TOKEN
python3 roblox-bridge/sandbox_up.py config             # MCP client JSON (HTTP + stdio)
python3 roblox-bridge/sandbox_up.py down               # stop the server and every peer
```

You get the whole MCP surface — tools, resources, prompts, the agent bus, the job
queue, the audit chain — against a stateful simulated DataModel. `--peers N` gives
you a fleet; each peer registers under its own id (`edit-sandbox01`, …).

### Point an agent at it

```bash
eval "$(python3 roblox-bridge/sandbox_up.py env)"
python3 roblox-bridge/arena_studio.py health
# or, for an MCP client:
python3 roblox-bridge/sandbox_up.py up --write-mcp .mcp.json
```

`up --write-mcp` writes the Streamable HTTP config with the bearer header and mode
`0600`, because that file contains a live token. `config` prints the same thing to
stdout if you would rather not write it down.

### What you are getting, precisely

The peers are a **harness, not an engine**. They hold a real hierarchy, run script
CRUD, hashes, attributes, tags, undo and the playtest lifecycle, but they return
canned tool results: `run_luau` reports success without executing your Luau, an
audit reports the shape it would report, and nothing renders. It is the right tool
for "does my agent loop work", "does the bus arbitrate", "does my client speak
Streamable HTTP", and the wrong tool for "is this game mechanic correct". For that,
attach a real Studio peer (`CONNECT.md`) — the agent code does not change.

### Safety defaults

| Default | Why | Override |
|---|---|---|
| `127.0.0.1` bind | A bridge on `0.0.0.0` is open admin to your network | `--host 0.0.0.0 --allow-exposed` (warns) |
| Token minted per sandbox, file `0600`, never in the repo | Two sandboxes must not share a credential | `--rotate`, `--token-file` |
| State under `roblox-bridge/bridge_state/sandbox/` | Job queue, bus and audit stay out of Git | `--state-dir` |
| `status` exits non-zero without a peer | CI can wait on it without parsing prose | — |
| `--read-only`, `--require-confirm` | Same gates the real bridge offers | pass through |

`down` removes the session file and keeps the logs. It only kills PIDs whose
command line still matches this sandbox, so a stale session file after a reboot
cannot take out an unrelated process.

---

## 2. GitHub relay — `roblox-bridge/gh_relay.py`

```
agent (restricted egress)          GitHub branch                 worker (open egress)
gh_relay.py submit ──────────────▶ jobs/<id>.json ─────────────▶ gh_relay.py work
                                                  ◀────────────── results/<id>.json
                                                                      │ POST /api/jobs
                                                                      ▼
                                                                server.py + Studio
```

### Create the branch

The relay owns exactly one directory, `.arena-relay/`, so the branch can live in a
dedicated repo **or** in this one without dragging project files into it.

```bash
# dedicated repo (recommended)
python3 roblox-bridge/gh_relay.py init --repo https://github.com/you/arena-relay

# or a branch in an existing repo — only .arena-relay/ is ever committed
python3 roblox-bridge/gh_relay.py init --repo https://github.com/you/Tunneling --branch arena-relay

python3 roblox-bridge/gh_relay.py doctor     # git reachability + is the bridge up?
```

`init` clones into `~/.arena-relay/<name>` (override with `--workdir`) and creates
an **orphan** branch: relay commits never appear in the project's history. Config
lands in `~/.arena-relay/config.json` (override with `--config` or
`ARENA_RELAY_CONFIG`).

### Submit from the restricted side

```bash
python3 roblox-bridge/gh_relay.py submit \
    --type run_luau \
    --payload-file job.json \
    --note "measure lobby floor count" \
    --agent claude \
    --wait 120
```

`--payload` takes inline JSON or `-` (stdin); `--payload-file` takes a path. The
job's `--ttl` (default one hour) bounds how long it waits for a worker. `--wait`
blocks for the result and exits non-zero when the job failed, so it reads like a
slow synchronous call.

### Tool calls, not just Studio jobs

`--tool` submits an MCP tool call instead of a bridge job. The worker issues
`POST /mcp` on its own bridge, so peer-free tools — `web_fetch`, `web_search`,
`search_tools`, `luau_check`, `audit_kit_integrity` — become reachable from a
workspace that cannot reach the bridge at all:

```bash
python3 roblox-bridge/gh_relay.py submit --tool web_fetch \
    --arguments '{"url":"https://create.roblox.com/docs/luau","format":"markdown"}' \
    --wait 120
```

Exactly one of `--type` (a job) or `--tool` (an MCP call) is required.
`--arguments` takes inline JSON, `-` for stdin, or `--arguments-file`.

### Work from the side that can reach the bridge

```bash
cd roblox-bridge
BRIDGE_URL=http://127.0.0.1:8077 python3 gh_relay.py work --interval 10
```

The worker claims one job at a time, posts it to `/api/jobs`, stores the result and
pushes. `--once` for cron, `--loops N` for a bounded run, `--idle-exit 300` to stop
after five quiet minutes, `--dry-run` to test claiming without touching Studio.

The token comes from `--token-file`, `$BRIDGE_TOKEN`, or a `bridge.token` /
`sandbox.token` in the working directory — **never** from the relay branch.

```bash
# with a sandbox on the same machine
BRIDGE_TOKEN=$(cat roblox-bridge/bridge_state/sandbox/sandbox.token) \
BRIDGE_URL=http://127.0.0.1:8077 python3 gh_relay.py work
```

### Read results, watch the queue

```bash
python3 gh_relay.py status --json
python3 gh_relay.py result 20261129T063208Z-c0b7d0 --wait 60 --json
python3 gh_relay.py gc --keep-days 7
```

A stored result carries both ids: `id` is the relay job (the file name), `jobId`
is the bridge's own job id (what a log or the Control Center shows).

### The concurrency model, stated plainly

* A claim is a file with a lease (default 900 s). **`git push` is the lock**: two
  workers may claim, exactly one push wins, the loser re-syncs, sees the winner
  and moves on. No locks, no daemon, no third service.
* A worker that dies mid-job loses its lease and the job becomes eligible again.
  **Jobs must therefore be idempotent.** `ping`, `survey_place` and most `run_luau`
  reads are; a half-applied `build` is not.
* Within one clone on one machine, a local `flock` serialises git so two workers
  cannot corrupt the index. Across machines the push race does the work.
* Latency is `--interval` plus a push/pull round trip — seconds. This is a job
  queue, not a tunnel: no streaming, no SSE, no interactive editing session. If
  you need a live loop, the agent has to be somewhere the bridge is reachable.
* Results larger than `--max-result-bytes` (256 KiB) are stored truncated, with a
  preview; the job still ran.

### What must never go in a payload

The branch is as readable as the repo. Job payloads and results are plain JSON on
it. Keep bridge tokens, cookies, API keys and personal data out of them — a worker
gets its credentials from its own environment. `gc` bounds growth, not disclosure.

---

## 3. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `port 8077 is already in use` | Another bridge (or your real one) owns it | `--port 0` for an ephemeral port, or stop the other process |
| `status` exits 1, `studio no peer` | Mocks died or the port moved | `down`, then `up` again; read `bridge_state/sandbox/logs/` |
| `refusing to bind a non-loopback address` | `--host 0.0.0.0` without opt-in | `--allow-exposed`, or publish with `setup.py --tunnel` instead |
| `bash: python3 sandbox_up.py: no such file` | Wrong directory | paths above are from the repo root |
| `error: no relay config at …` | `init` not run, or `--config` differs | run `init`, or pass the same `--config` every time |
| `git push failed` during `submit` | No push credentials for the remote | `gh auth login`, an SSH key, or a PAT via a credential helper |
| `work` prints `idle` forever | Worker is looking at a different branch/clone, or jobs are claimed by a dead worker | `status --json`, wait out the lease, `--dry-run` to test claiming |
| `action: expired` | The job waited longer than its `--ttl` | re-submit with a larger `--ttl` |
| `submit --wait` times out with `no result for …` | Nobody is running `work` — `--wait` waits for a worker, not for a Studio | start `work` (or drop `--wait` and poll `result`) |
| `submit` says `exactly one of --type … or --tool` | Both or neither were passed | pick one: `--type` for a bridge job, `--tool` for an MCP call |
| A `--tool` job fails with `isError` | The tool itself refused (policy, bad args, disabled feature) | read `result.error`; tool errors are reported, not retried |
| Bridge unreachable from the worker | Wrong `BRIDGE_URL`, bridge down, or the worker is in the restricted workspace | run `work` where the bridge is; `doctor` says which |
