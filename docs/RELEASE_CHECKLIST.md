# V7 release checklist, migration & rollback

This document defines what "V7 ready" means and how to cut and revert a release.
It is the offline companion to `roblox-bridge/docs/V7_STATUS.md` (which tracks
implemented work and verified behavior).

**V7 LIVE ACCEPTANCE §1 IS RECORDED AS COMPLETE (2026-12-05).** The B1–B7 gate ran
twice against a live Roblox Studio play session over a Cloudflare tunnel with
verdict `pass` (8/8), plus the B5a `no_peer` and B5c mid-probe Studio-stop drills;
evidence is summarized at the bottom of this file and in
`roblox-bridge/docs/V7_STATUS.md`. Version identifiers were bumped to `7.0.0`
afterwards, as this checklist requires.

## 0. Pre-flight (must be green in CI, every time)

These mirror `make ci` and the `AGENTS.md` golden rules. Run them locally before
any release cut; CI runs them verbatim.

- `python3 -B roblox-bridge/test_bridge_mcp.py` — full MCP/bridge regression
  (284 test methods; `make test-fast` skips two nested self-test suite runs).
- `bash tools/check_lint.sh` — ruff + the blind-except (BLE001) ratchet. Exit 2
  means ruff is not installed; that is an environment gap, not a pass.
- `bash roblox-bridge/tools/check_globals.sh roblox-bridge` and
  `bash roblox-bridge/tools/check_globals.sh roblox-kit` — undefined-global scan
  over the bridge and kit Luau.
- `python3 -B tools/verify_licences.py` — kit asset licence manifest.
- `python3 roblox-bridge/image_pipeline.py --check` — committed asset manifest.
- `node roblox-bridge/tools/dashboard_harness.js` — dashboard XSS/CSP contract.
- `python3 -B tools/emit_facts.py --check` — `docs/FACTS.md` and every doc claim
  agree with the tree (regenerate with `make facts` if a count legitimately
  changed).
- `bash tools/check_secrets.sh` — nothing credential-shaped is tracked.
- `git status --porcelain roblox-kit/` must be empty — the suite can regenerate
  kit assets; kit churn is never committed.

## 1. Release gating — what "ready" requires (handoff B1–B7)

These are **live, operator-run** checks. They cannot be satisfied by offline
tests and are the reason V7 is not yet ready. Each must be performed against a
real Roblox Studio session and recorded with sanitized output.

1. **Server-DM peer readiness**: start a real Studio play session; the server-DM
   peer is listed, `online`, and `idle` before any job is sent.
2. **10s server probe**: `execute_luau` with `dm='server'`, `timeout=30` (or 60),
   source `local t0=os.clock(); task.wait(10); return {elapsed=os.clock()-t0}`.
   Confirm the returned value, final job status, claimed peer, and the matching
   audit outcome/sequence.
3. **Death/respawn + clock-progression probes**: run the death/respawn probe
   (kill humanoid, await `CharacterRemoving` and respawn) and a clock-progression
   probe; bound every wait and clean up connections/instances. These exercise the
   same server-peer lifecycle the offline tests cover.
4. **Five-run repeatability**: repeat the 10s server probe five times; check
   `peerId`, `busy`, job state, status, and audit rows for a busy→idle or
   `no_peer` race. Distinguish `done`, `error`, `queued`, and `running`; do not
   cite a locally simulated peer as live evidence.
5. **Genuine failure cases** (must report truthfully, never an uninformative
   queued timeout):
   - no connected server peer → `no_peer`;
   - a probe whose own `_timeout` is shorter than the code runtime → `probe_timeout`;
   - a claimed peer disappearing → `peer_gone` / crash-loop.
   Confirm `auditSeq` is returned whenever an audit row exists.
6. **No regression**: edit-DM execution and server `ping` telemetry remain
   unaffected by the server-DM changes.
7. **Bundled toolchain**: the checksum-pinned **Luau 0.748** Linux/Windows
   installers are run so the bundled binaries are actually 0.748. Until then the
   bundled binaries are NOT 0.748 and must not be described as such.

Record PASS/FAIL + sanitized evidence per item in `V7_STATUS.md` before tagging.

**Turnkey runner (`jobs/live_acceptance.py`):**

```sh
# Offline preview (lists B1–B6 requirements + checks local bundled Luau B7):
make v7-plan

# Live B1–B7 run against a connected Studio play session (redacts token automatically):
python3 -B jobs/live_acceptance.py --v7-gate \
  --url http://127.0.0.1:8077 --token "$BRIDGE_TOKEN" \
  --markdown-out handoff/v7-gate.md --json-out handoff/v7-gate.json

# Live no_peer check (run with NO server-DM peer connected):
python3 -B jobs/live_acceptance.py --v7-gate --check-no-peer \
  --url http://127.0.0.1:8077 --token "$BRIDGE_TOKEN"
```

## 2. Cut a release (once §1 is fully green)

1. Ensure the branch is up to date and §0 is green (`make ci`).
2. Bump version identifiers only after §1 is recorded as complete.
3. Build and verify the curated source archive with `make release-zip`
   (`python3 -B roblox-bridge/tools/build_release.py --verify-after`), which
   checks the sidecar `.sha256`, internal `MANIFEST.sha256`, path safety, and
   absence of credentials/runtime state.
4. Tag and publish per the project's existing release flow; announce the
   migration notes below to operators.

## 3. Migration notes

- **State schema**: bus/bridge state is versioned. On first connect after an
  upgrade, the bridge migrates persisted state automatically; review
  `state_backup.py` and `bus_core.py` notes for the current schema version.
- **Tool contracts**: the `run_luau` / `run_playtest_scenario` `timeout` default
  moved to `PROBE_TIMEOUT_DEFAULT_S` (env `ARENA_PROBE_TIMEOUT_S`, clamped
  30–120). Operators who pinned very short timeouts may need to raise them; the
  server-side job watchdog is floored at 30s so a short probe is always reaped
  after its plugin.
- **Peer lifecycle**: server/client peers that own a running job now read as
  `busy` + `online` (and are skipped by playtest eviction). Downstream consumers
  that treated a stale-age server peer as offline must now honor the `busy` flag.

## 4. Rollback procedure

Stop the bridge before any restore/rollback operation.

- **Verify backup integrity (read-only)**:
  `python3 -B roblox-bridge/arena_studio.py bus-backup verify <name>.json`
  validates schema, credential exclusion, symlink rejection, and the canonical
  SHA-256 `stateSha256` digest without touching `bus.json`.
- **Dry run first** (default, safe):
  `python3 -B roblox-bridge/arena_studio.py bus-backup import <name>.json`
  reports what would change without writing.
- **Apply a restore**: an applied restore preserves the existing target to a
  mode-`0600` `.pre-restore` rollback file, refuses to overwrite an existing
  rollback file, and reports its path. `bus-backup rollback` has dry-run and an
  explicit `--apply` recovery; it keeps the current state as `.post-rollback`
  before consuming the rollback file.
- **Token compromise / rotation**: `python3 roblox-bridge/setup.py --rotate`
  rotates the operator token. `check_secrets.sh` guards the current tree only —
  a secret ever committed stays in history until the repo is rewritten, so rotate
  rather than delete.
- **Verify after rollback**: re-run §0 and confirm `git status --porcelain
  roblox-kit/` is empty.

## 5. Quality record

The consolidated quality record is `roblox-bridge/docs/V7_STATUS.md`
(implemented work, verification so far, and remaining blockers). `docs/FACTS.md`
is generated and must agree with the tree. Offline test counts are not a
substitute for the §1 live acceptance; both are required.
