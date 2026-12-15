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

### Persistent draft authoring is a separate feature

The MCP `virtual_studio` tool is **not** the `sandbox_up.py` mock Studio peer.
It stores a separate local draft workspace in
`BRIDGE_STATE_DIR/virtual_studio/` (default `roblox-bridge/bridge_state/virtual_studio/`)
and does not connect to, or claim to emulate, Roblox's engine. Use it to create or
revise a staged service tree, inspect it, compare two drafts with a bounded
structural diff, run static scene/UI/available-Luau preflight, render a software
viewport, and export RBXLX for opening in Studio. The diff reports changed service
properties and hierarchy paths, including added/removed nodes, changed fields,
child order and source hashes. It never returns script source; property/attribute
values are omitted unless `includeValues=true`, which may reveal private draft data.
Draft source is checked only when supplied; an unavailable local Luau checker is
reported as unverified. Compare through MCP with
`virtual_studio({"action":"diff","baseStageId":"baseline-id","stageId":"candidate-id"})`;
`limit` caps returned change records while summary counts cover the full comparison.
Same-named siblings are distinguished by occurrence; without stable authored IDs,
reordering duplicates can look like field edits. Reading a stage externally changed
on disk may also trigger the existing integrity repair, updating its hash and
invalidating stale simulation/export receipts. No physics, replication, network
ownership, live rendering or Luau VM is simulated.

Draft lifecycle actions include:

- `clone` forks staged content into a new draft without simulation/export receipts.
- `restore` copies a baseline into a target only after explicit confirmation and
  matching expected target and baseline content hashes. A content change invalidates
  the target's stale receipts; restoring identical content is a no-op.
- `manifest` creates `arena-virtual-studio-manifest/1`, a source-free summary of the
  content hash, instance count, preflight receipt, and recorded RBXLX receipt. Its
  `manifestSha256` is the canonical JSON digest of the manifest fields, excluding
  that digest and the MCP `ok` response wrapper; it detects accidental edits but is
  not a signature or attestation. Artifact bytes are not re-read by manifest
  generation. The manifest omits script source, local artifact paths, credentials,
  Universe IDs and Place IDs.
- `save_manifest` writes the latest manifest for that draft under the private
  `virtual_studio/manifests/` directory (mode `0600`) and returns only its filename
  and digest. `verify_manifest` checks the saved file's digest, draft identity and
  current content hash; it detects corruption/staleness but does not authenticate
  who created the manifest.
- `verify_export` safely reads a recorded RBXLX from the draft workspace or an
  allowed import root and compares byte count and SHA-256 with the export receipt.
  It does not expose the local path or parse/validate Roblox semantics. A verified
  byte receipt is not Studio, engine or playtest acceptance.
- `instance_inventory` pages stable occurrence-qualified instance paths and returns
  only names, classes, tags, child counts and a source-presence flag. Optional filters
  select a supported service, exact class, case-insensitive name substring or exact
  tag. Property/attribute values and source are never returned; the service's total
  count is separate from the filtered match count.
- `script_inventory` pages script paths, classes, byte/line counts and source hashes
  without returning source. `dependency_audit` scans a bounded set of staged scripts
  and resolves simple same-line `require(script.Parent.X)` or direct service-root
  paths to `ModuleScript`s. Duplicate child names are reported as ambiguous; missing,
  non-module, numeric external-asset and dynamic expressions are labeled separately
  with caller path, line and column. It scans at most 200 scripts, 4 MiB of source, 30 seconds and 10,000 references,
  with pages of at most 200; consult `coverage.complete` and `truncatedReason` before
  treating results as complete. This is a source-pattern heuristic, not a Luau parser;
  comments/strings can create false positives and multiline/complex expressions may be
  missed. It never returns source text.
- `audit_assets` checks staged `rbxasset://arena_assets/` references against the
  local asset lock and disk; cloud IDs are informational when the kit has no cloud-ID
  mapping. These are bounded, offline, read-only checks. `security_audit` runs 20
  source-pattern heuristics for common risk areas; it returns
  rule counts, line numbers and source hashes, never script text. It is not a Luau
  parser or exploit proof. Findings require review and private-place tests; a clean
  report is not runtime security certification.

Open the export in real Studio and run private playtests.

`publish_staged_place` is a separate, destructive Open Cloud action. It requires a
passing preflight for the exact current content hash, explicit
`confirmPublish=true`, the bridge confirmation gate when enabled, target Universe
and Place IDs, and `ROBLOX_OPEN_CLOUD_API_KEY` on the bridge host. `Saved` uploads
a saved version; `Published` explicitly promotes the version live. The release path
rechecks the stage receipt after export, records the RBXLX byte-level SHA-256, and
uploads the captured bytes rather than reopening a mutable artifact path. A stage
edit before the final check aborts; a later edit cannot change the already-pinned
upload body.
Prefer a saved version until the artifact has been opened and playtested privately.
Do not put the API key into an MCP argument or a draft file.

`build_rig_animation` produces bounded Luau keyframe data and a ModuleScript that
applies `Motor6D.Transform`; it is code-driven and is **not** a Roblox Animation
asset upload. Confirm joint names and pose behavior against the intended R6/R15
or custom rig in Studio.

The software viewport also exposes `draft`, `balanced` and `high` quality tiers.
Lower tiers rasterize at reduced internal resolution and cap the closest parts;
all tiers cull off-screen geometry. Output dimensions remain unchanged, and the
metrics distinguish total, selected, visible and culled parts. These are rendering
performance controls, not engine performance measurements.

## Offline local Luau module graph audit

`audit_luau_module_graph` is a separate read-only MCP tool for reviewing a local
`.lua`/`.luau` package before importing or syncing it. Supply `localDir` under an
allowed import root. It inventories only relative filenames, follows simple
same-line `require(script.Parent.X)` and literal
`require(script.Parent:WaitForChild("X"))` paths, reports resolved/ambiguous/missing,
non-module, numeric external-asset and dynamic references, and identifies cyclic
ModuleScript dependencies. Results are paginated with `cursor`/`limit`; cycles are
reported separately. Neither source text nor an absolute directory path is returned.

The audit is bounded to 1,000 files, 5,000 directories, 20,000 directory entries,
4 MiB total source (512 KiB per file), 10,000 references and 30 seconds. It does not follow symlinks;
`coverage.complete` and `truncatedReason` state when the report is partial. The resolver
is heuristic: comments/strings can cause false positives, and multiline, service-root,
or dynamic module lookups may be missed. It is not a Luau compiler, runtime check,
security certification, or proof that every package entry point is valid. Use
`luau_check` for available local compiler/analyzer checks and validate behavior in a
private Studio place.

## Offline local Roblox API compatibility audit

`audit_luau_api_compatibility` is a separate, read-only MCP tool for a local
`.lua`/`.luau` directory under an allowed import root. It uses a small curated set
of migration checks for legacy global `wait`/`spawn`/`delay`/`tick` calls, deprecated
Model pivot methods, older ray and Region3 query APIs, the `Blacklist`/`Whitelist`
raycast filter enum names, and `Instance.new` of selected BodyMover classes. Findings
show a relative path, line and column, rule ID, explanation and suggested replacement;
script contents and absolute paths are never returned. Results use a zero-based
`cursor` and `limit` (at most 200 findings per page).

The audit is bounded to 1,000 files, 5,000 directories, 20,000 directory entries,
4 MiB total source (512 KiB per file), 10,000 findings and 30 seconds. Symlinks are
skipped and `coverage.complete` / `truncatedReason` disclose partial scans. Comments
are ignored, but this is still a heuristic—not a complete Roblox API database or a
Luau parser. Shadowed names, dynamic class names and multiline patterns can produce
false positives or missed findings; replacements may require design changes. Check
current Roblox API documentation and validate migrations with `luau_check` and an
authorized Studio test.

## Offline WAV asset-quality audit

`audit_wav_quality` is a separate, read-only MCP tool for quality-checking local
`.wav` assets before import. Supply `localDir` under an allowed import root. It
measures uncompressed integer PCM (8/16/24/32-bit, up to eight channels): duration,
sample rate, peak and RMS dBFS, digital clipping, per-channel DC offset, and leading /
trailing silence. Findings use the configurable `silenceThresholdDbFS`,
`maxEdgeSilenceMs` and `maxDcOffset` review thresholds. Output contains relative
filenames and metrics only—never audio bytes or absolute paths—and is paginated by
`cursor`/`limit` (up to 200 files per page).

The scan is bounded to 500 files, 5,000 directories, 20,000 directory entries,
16 MiB per file, 64 MiB and 5,000,000 samples per audit, and 30 seconds. Symlinks
are skipped; `coverage.complete` and `truncatedReason` expose partial work. Compressed
formats such as OGG/MP3 and unsupported WAV subtypes are reported as unsupported,
not decoded. Signal metrics are heuristics, not a listening test, Roblox upload
validation, or loudness-compliance certification. Use an audio player and the target
Studio/client mix for final review.

## Offline PNG asset-structure audit

`audit_png_assets` is a separate, read-only MCP tool for local `.png` files under an
allowed import root. It checks required PNG chunk ordering and CRCs, the zlib stream and
non-interlaced scanline framing, then reports width, height, pixel count, bit depth,
color type, channel count and declared transparency. It returns no image bytes or
absolute paths and is paginated by `cursor`/`limit` (up to 200 files per page). It
does not render pixels, assess visual design, or determine whether an image looks
correct. Adam7-interlaced and animated PNGs are reported as unsupported rather than raster-checked.

The default review thresholds are `maxDimension: 4096` and `maxPixels: 8388608`;
these are configurable review signals, not Roblox upload or rendering limits. The
scan is bounded to 500 files, 5,000 directories, 20,000 directory entries, 16 MiB
per file, 64 MiB of file data, 16,777,216 pixels per file, 64,000,000 pixels total,
64 MiB decompressed data per file, 128 MiB total, and 30 seconds. Symlinks are
skipped; check `coverage.complete` and `truncatedReason` before treating a report as
complete. Corrupt PNGs are reported without returning their content.

## Offline DataStore call-safety audit

`audit_datastore_safety` is a separate, read-only MCP tool for `.lua`/`.luau` files
under an allowed import root. It recognizes selected direct DataStore-style calls on
store-like receiver names and reports calls not syntactically nested in `pcall` or
`xpcall` (`RBXDS001`). It also flags `SetAsync` for a concurrency review (`RBXDS002`);
`SetAsync` is not automatically wrong, and `UpdateAsync` should only be used when the
game's merge/session policy calls for it. Results include relative path and source
location, not source text or literal keys; findings use `cursor`/`limit` pagination.

This is a curated lexical heuristic, not a Luau type checker or persistence
certification. It does not resolve receiver aliases, shadowed `pcall` names or helper
wrappers: a call inside a wrapper such as `attempt(function() ... end)` can still be
reported even when that helper internally catches errors. It also cannot establish
retry/fallback correctness, transform behavior, session ownership, shutdown saves
(`BindToClose`), or cross-server safety. Check every finding against the surrounding
code, run `luau_check`, and exercise failure paths with isolated data in Studio.

Scanning is bounded to 1,000 files, 5,000 directories, 20,000 entries, 4 MiB total
source (512 KiB per file), 10,000 call sites/findings, and 30 seconds. Symlinks are
skipped; inspect `coverage.complete` and `truncatedReason` before relying on a report.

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
