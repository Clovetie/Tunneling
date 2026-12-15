# WORKFLOW — the canvas, push/pull control and the review loop

_Applies to bridge `7.0.0`. Model: `roblox-bridge/workflow_core.py`. UI:
`roblox-bridge/static/workflow_canvas.js` (Control Center **Workflow**) and `roblox-bridge/static/facility.js` (**Facility**).
Tests: `roblox-bridge/test_workflow_core.py` (45 tests), plus the canvas and Facility checks in
`roblox-bridge/tools/dashboard_harness.js` (34 checks)._

The canvas answers one question — *what is every agent doing right now, and what
should it be doing instead?* — and gives the operator two verbs to act on it:

* **push** work onto an agent (a new task, an assignment, a directive);
* **pull** finished work back off the board (the result and its artifacts), then
  approve it or send it back.

It is a view of `AgentBus`, not a second store. Anything the canvas shows can be
read from `agent_bus`; anything it changes goes through the bus's lock, history
and persistence.

---

## 1. Data model

`GET /api/workflow` returns one snapshot (`schema: "arena-workflow/1"`):

| Field | Meaning |
|---|---|
| `nodes` | one per agent, one per task. Agent: `name`, `role`, `status`, `online`, `busy`, `openTasks`, `inboxUnread`, `currentTaskIds`. Task: `title`, `status`, `lane`, `priority`, `assignee(Name/Id)`, `createdBy`, `ageSeconds`, `leaseRemainingSeconds`, `blockedBy`, `dependsOn`, `tags`, `review`, `pulledAt`, `hasResult`, `resultPreview`, `artifacts`. |
| `edges` | `assigned` (agent → task), `created` (agent → task, only when the creator is a registered agent), `depends_on` (blocker → task). An edge whose endpoint is not on screen is dropped, never drawn to nowhere. |
| `lanes` | task ids per lane, in order: `queued`, `active`, `blocked`, `review`, `done`. |
| `counts` | agents, agents online/busy, per-lane counts, `open`, `pulled`, `unassigned`. |
| `activity` | the last bus events (the canvas ticker). |

**Lane is derived, never stored.** `todo → queued`, `in_progress → active`,
`blocked → blocked`, `cancelled → done`, and `done` splits by review state:
`done` with no `approved` verdict is `review`, otherwise `done`. That is why the
board and the canvas cannot disagree about what "open" means.

**Review is a separate field, not a status.** `task.review = {state, by, at, note}`
with `state ∈ {approved, changes_requested}`. `changes_requested` also moves the
task back to `todo` and clears its lease, so the assignee's next claim sees it
again; `approved` leaves the task `done`.

**Pulling is not completing.** `pull_task` records `pulledAt`/`pulledBy` and a bus
event; it refuses anything that is not `done`/`cancelled`. A pull can never mark
work finished or resurrect it — only `review_task` changes a verdict.

---

## 2. Actions

`POST /api/workflow` (and `workflow_board` over MCP) take `action`:

| Action | Scope | What it does |
|---|---|---|
| `board` / `snapshot` | read | the snapshot above; `includeDone`, `limit`, `lane`, `status` |
| `scorecard` | read | per agent: claimed, completed, cancelled, changes requested, pulls, average/median cycle time (claim → completion) |
| `brief` | read (`write` needs write) | the board as markdown (default), plain text or self-contained HTML |
| `push_task` | write | `title` (required), `detail`, `agentId`/`assignee`, `priority`, `tags`, `dependsOn`, `subtasks`, `estimateMinutes`, optional `directive` (+`pinDirective`) sent over the operator chat |
| `push_directive` | write | `message` to one agent or everyone, pinnable |
| `claim` | write | give an unclaimed task (or distinct `subtaskId` collaborator lease) to an agent with a lease |
| `complete_subtask` | write | mark a leased `subtaskId` done for the active participant lease owner (`result` optional) |
| `assign` | write | (re)assign; names resolve to ids |
| `pull_result` | write | finished task → `{task, result, artifacts, pulledAt, pulledBy}` |
| `review` | write | `decision: approved | changes_requested`, optional `note` |

Errors are typed: unknown task → `404`, bad input / wrong state → `400`
(`KeyError` and `ValueError` from the bus are mapped, never leaked as 500s).

`workflow_brief` is the read-only document view; `write: true` saves under
`bridge_state/reports/` and the file name is reduced to its basename, so a report
can never be written outside that directory.

---

## 3. The canvas tab

The Workflow tab of the Control Center (`g` then `w`). What is worth knowing:

* **Layout** is computed client-side by a pure function (`WorkflowCanvas.layout`)
  — agents in the left column, one column per lane, agents always visible even
  when a lane filter is on. Manual drags are stored per card id in
  `localStorage.arena_wf_positions`; **Auto layout** clears them. **Export layout**
  and **Import layout** transfer bounded `arena-wf-layout/1` JSON (max 64 KiB,
  finite coordinate validation). A toggleable bottom-right **Minimap** (`Map`)
  shows card positions and lets you click/drag to pan the viewport.
* **Cross-linking**: both Workflow and Facility inspectors
  link directly to each other via **Open in Facility** / **Canvas**.
* **Polling** is 2.5 s and only while the tab is active and the document is
  visible; `Pause` stops it and shows the last snapshot. `r` re-reads everything.
* **Selection** opens the inspector: task details, assign/claim, pull, approve,
  request changes; agent details, its tasks, and push/directive buttons prefilled
  for that agent.
* **Pulled results** land in a tray (last 12) with the result text and artifact
  paths. **Copy brief** puts the markdown standup on the clipboard.
* Rendering never assigns `innerHTML`: cards are built with `createElement` and
  `textContent`, so task titles and agent names are inert text by construction.
  The harness asserts the source stays that way.

---

## 4. Security

* `GET /api/workflow` needs `read`; every write action needs `write`.
* Under the read-only Inspector (`--read-only`) writes return `403`; `board`,
  `scorecard` and a non-writing `brief` still work.
* `is_read_only()` is the single classifier used by the REST gate, the MCP
  dispatcher and `tools/list` filtering. `brief` is read-only *unless* it writes.
* Every write is audited (`workflow.<action>`) and counted
  (`bridge_workflow_actions_total{action}`).
* Report writes are confined to `bridge_state/reports/`.

---

## 5. Limits

* The snapshot caps tasks (`limit`, default 200 on REST / 300 in the brief) and
  result previews (400 chars), so one huge result cannot bloat the poll.
* Canvas positions are per browser; they are not server state and do not follow
  the operator to another machine.
* The board is not a scheduler: nothing auto-claims, auto-assigns or auto-reviews.
  `sweep`/the reaper still handle dead agents' leases, as before.
* The canvas shows what the bus knows. An agent that never registers is invisible
  no matter what it is doing in Studio.
