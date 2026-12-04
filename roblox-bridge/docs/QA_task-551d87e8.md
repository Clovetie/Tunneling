# QA follow-up: task-551d87e8

## Scope and evidence

This checkout does not contain `QA_Playtest_Report_task-551d87e8.md`, and no live Studio/tunnel session was available during this work. The changes below were verified against the repository's local MCP/HTTP harness, instrumented mock Studio peers, and offline regression tests. They do not prove behavior against Place1 or Studio 0.749.

## Fixes implemented

- `self_test` runs its internal suite with a 600-second default timeout, bounded to 900 seconds. The HTTP self-test route also uses 600 seconds instead of 180. Timeout is reported as `suite.status: timeout` with captured output when available.
- Per-tool rows report `pass`, `fail`, or `not_measured`. A tool without observed fixture calls is no longer converted into a false failure. The aggregate exposes `coverageComplete`; suite success is kept separate from coverage completeness.
- Modern MCP calls whose configured estimate exceeds the 90-second HTTP safety window automatically start as MCP tasks and return a task handle before execution. This includes `self_test`, `run_testez_suite`, `run_studio_tests`, and `run_playtest_scenario`. Clients poll with `tasks/get`; explicit task calls still use the existing task extension. Gate evaluation happens before automatic tasking. Legacy protocol calls retain their inline compatibility behavior.

## Captured verification output

The end-to-end self-test invocation produced:

```text
CHECK | STATUS | DETAIL
mock regression suite | pass | OK
Studio scratch cycle | skipped | disabled
registered MCP tools | pass | 110 measured; 0 not measured; failures: none
```

The 110 tool measurements came from the isolated regression suite/instrumented local harness. They are not 110 real Studio calls.

The local MCP-over-HTTP long-call test produced:

```text
AUTO_TASK_HTTP status=200 elapsed=0.003s taskId=task-eedc97f277de45d7a59b poll=tasks/get
```

The exact task ID is run-specific. This proves prompt local response and task polling, not that a Cloudflare tunnel edge was exercised or that a live 524 is impossible.

## Section 3 regression coverage

| Requested check | Result here | Boundary |
|---|---|---|
| MCP initialize/session handling/tools list (110 tools) | Passed in local MCP/HTTP tests | No remote client session |
| `diagnose_connection`, `list_studios`, `get_studio_state` | Passed in regression fixtures | Local/mock bridge only |
| `survey_place`, `get_console_output`, `probe` read-only path | Passed in core-tool fixtures and safety tests | Mock Studio, no live place |
| `capture_viewport` software rasterizer/PNG | Passed in offline renderer and MCP fixture tests | Locally rendered/mock data, not the specified place |
| `playtest_capabilities` | Passed in fixture tests | Mock service capability response |
| `audit_3d_scene` | Passed in scene-audit fixtures | Does not inspect Place1 |
| Studio scratch write/read/delete smoke | The isolated test covers its stubbed cycle; live smoke was skipped | No live Studio mutation performed |
| `operator_chat` history/reply | Generic reply/history tests pass | The specific previously sent mobile-UI directive/reply was not available to inspect |

## Still requires the operator's live session

- **B edge confirmation:** the HTTP 200 local response is not a Cloudflare tunnel test. Verify using a modern MCP client against the tunnel and poll the returned task ID.
- **C floating camera part:** inspect `Workspace.CameraPositions.TitleScreenCameraPos2` and its support/intent in Studio before snapping it; no live change was made.
- **D asset warnings:** inspect references in the live place/asset manager before deleting or replacing assets; no references were edited.
- **E playtest input paths:** start a real session, exercise scenario input and desktop/tablet/mobile device simulations, and stop it. No playtest or UI/layout changes were made; preserve the pending mobile-UI design directive.
- Confirm the existing operator-chat reply and the exact conversation state in the live session.

Do not claim live Place1, Cloudflare 524, asset cleanup, camera correction, mobile layout, or real input-path acceptance from these local results.
