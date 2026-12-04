# Server-DM Jobs — Diagnostic & Offline Verification Report

> **Status: OFFLINE / NOT LIVE-VERIFIED.** This document records a code review of
> PR #8 (`c90765c`, "Harden server DM jobs and Facility collaboration") plus
> deterministic *local* tests added in this session. It does **not** reproduce the
> live Roblox Studio / tunnel behavior the user reported. V7 remains **IN PROGRESS /
> NOT READY**. The live acceptance items from the handoff (B1–B7) are still open.

## 1. Reported symptoms (user-supplied evidence — not independently reproduced)

Treated as supplied observations, not as behavior this session measured:

- `task.wait(1..6)` server-DM Luau jobs passed; `task.wait(7)` was inconsistent;
  `task.wait(8)` failed with `probe_timeout`.
- A death/respawn probe with ~7.5–8 s of waits failed.
- Runtime peers were evicted around ~6.7 s and recreated lazily, producing
  `no_peer` gaps.
- Example audit record: `job.error`, type `run_luau`, error
  `probe_timeout: timed out waiting for runtime result; probe was cleaned up`.
- User wants a 10 s async probe, repeatability across five runs, truthful failure
  reasons, job/audit correlation, and no regression to edit-DM jobs or server ping.

## 2. Root-cause analysis (from PR #8 source review)

`roblox-bridge/ArenaBridge.lua` → `executePlayProbe` computes

```
deadline = os.clock() + math.clamp(tonumber(timeout) or 30, 1, 120)
```

So at the Lua level an 8–10 s wait is well inside the default 30 s probe window.
The reported `probe_timeout … probe was cleaned up` therefore points at the
**server-side job/peer lifecycle**, not the Lua probe deadline:

- A server peer cannot heartbeat while its synchronous job handler runs
  (`BridgeState._active_peers_unlocked`, `roblox-bridge/server.py`).
- Once its `lastPoll` age exceeded `PEER_ONLINE_WINDOW`, the eviction / watchdog
  logic tore the peer and/or its in-flight job down, yielding `no_peer` gaps and a
  misleading "queued timeout" instead of the real probe reason.

PR #8 addresses this on the MCP/server side:

1. **Peer in-flight lifecycle** (`server.py`): a peer that owns a running job is
   exposed as `busy` + `currentJobId` and treated as `online` despite a stale
   heartbeat; `evict_playtest_peers` skips busy peers; `BridgeClient.submit_job`
   filters busy peers out of dispatch targets and returns `peer_busy` (not
   `no_peer`) when a matching online peer is busy.
2. **Timeout widening** (`mcp_core.py`): `PROBE_TIMEOUT_DEFAULT_S` from
   `ARENA_PROBE_TIMEOUT_S`, default 60, clamped to 30–120 (invalid → 60);
   `execute_luau` waits `timeout + 5` (capped 120) and sends `_timeout` to the
   plugin; `submit_job` sets the job-watchdog `body["timeout"] =
   min(120, max(30, wait + 5))` so the plugin's bounded probe always fires before
   the server-side watchdog.
3. **Truthful error surface** (`_unwrap_job`): includes the actual job error, job
   id, audit sequence, and claimant; a still-running job is described as running on
   its peer instead of "never connected". `NoPeerError` preserved for no-peer.
4. **Audit ordering** (`reap_jobs`, `complete_job`): the completion event is
   signalled only after the audit row is appended, so a waiter reads the
   correlation sequence.

## 3. What was verified offline (this session)

- **Repo reality**: on `main`, `HEAD = 91d53ef` is the merge of PR #8
  (`c90765c`); working tree was clean. No branch switching; new work is on
  `arena/server-dm-offline-verification`.
- **Code review** confirms PR #8 implements the items above verbatim (diff read
  directly, not assumed from the handoff).
- **Deterministic local tests added** — `roblox-bridge/test_bridge_mcp.py::
  TestServerDmJobHardening` (10 methods), covering the MCP-side paths PR #8 left
  untested:
  - `peer_busy` vs `no_peer` / `no_client_peer` in `BridgeClient.submit_job`,
    and that no job is posted in either error case.
  - `execute_luau` timeout math: plugin `_timeout` = requested (clamped 120),
    MCP dispatch `wait = timeout + 5` (capped 120).
  - Job-watchdog margin `min(120, max(30, wait + 5))` across the floor and cap.
  - Reaper + playtest-eviction keep a ≥10 s job alive on a *stale, busy* peer
    (the reported ~6.7 s eviction race).
  - Five-run repeatability of a simulated 10 s server probe with job↔audit
    sequence correlation, and a failed probe carrying `auditSeq` to the waiter.
- **`make test-fast` passes** with the new tests included (276 test methods, no
  regression). `git diff --check` is clean.

## 4. NOT verified — outstanding acceptance (handoff B1–B7)

Live, operator-run checks still required before V7 can be called ready:

1. Real Studio play session; server-DM peer listed, online, idle.
2. `execute_luau` with `dm='server'`, `timeout=30` (or 60), source
   `local t0=os.clock(); task.wait(10); return {elapsed=os.clock()-t0}`; confirm
   returned value, final job status, claimed peer, matching audit outcome/seq.
3. Death/respawn probe + clock-progression probe with bounded waits and cleanup.
4. Same 10 s server probe repeated five times; check `peerId`, `busy`, job state,
   status, and audit rows for a busy→idle or `no_peer` race.
5. Genuine failure cases: no connected server peer; probe timeout shorter than
   runtime; claimed peer disappearing. MCP must say `no_peer`, `peer_busy`,
   `probe_timeout`, `peer_gone`/crash-loop, or the real job error — never an
   uninformative queued timeout.
6. Edit-DM execution and server ping telemetry remain unaffected.
7. Bundled **Luau 0.748 Linux binary refresh** is still outstanding: the GitHub
   release-asset download was blocked by egress policy (redirect host). Current
   bundled binaries are **not** 0.748 and must not be claimed as such.

## 5. Honesty / egress notes

- No live tunnel or Studio tests were run. The 10 s wait is *simulated* at the
  job/peer-state layer; it is not a substitute for a real runtime probe.
- Network policy was respected: no bypass to arbitrary tunnel hosts; the 0.748
  binary download was not retried after the documented redirect failure.
- No multiplayer, DataStore, publishing, performance, or security proof is claimed.
