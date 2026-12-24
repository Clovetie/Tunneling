"""Workflow canvas core: the live graph of agents, tasks and the work between them.

The dashboard's canvas is the *view*; this module is the model. It turns the agent
bus (presence + task board + activity feed) into one flat, deterministic snapshot
that a browser, an MCP tool and a test can all read the same way:

  * **nodes** — one per agent and one per task, with the fields the canvas draws;
  * **edges** — `assigned` (agent → task), `created` (agent → task) and
    `depends_on` (task → task, pointing at the blocker);
  * **lanes** — queued / active / blocked / review / done, so the board and the
    canvas cannot disagree about what "open" means;
  * **kpis** — the numbers in the canvas header;
  * **activity** — the last few bus events, for the ticker.

Two directions of control, which is what the canvas is for:

  * **push** — `push_task` and `push_directive` put work and instructions *onto* an
    agent (a task with an assignee, an operator chat message, optionally pinned);
  * **pull** — `pull_result` takes a finished task's result and artifacts *off* the
    board, `claim` pulls a queued task onto an agent, and `review` accepts the
    result or sends it back.

Nothing here mutates state directly: every write goes through `AgentBus`, which
owns the lock, the history, the leak-safe lease handling and the persistence.
"""

from __future__ import annotations

import json
import re
import time

SCHEMA = "arena-workflow/1"
WORKFLOW_VERSION = "8.3.0"

#: Actions that only read. Everything else needs a write-scoped credential.
READ_ACTIONS = frozenset({"board", "snapshot", "scorecard", "brief", "templates", "package_export"})
ACTIONS = ("board", "snapshot", "scorecard", "brief", "templates", "package_export", "package_import", "push_task", "push_directive",
           "pull_result", "claim", "complete_subtask", "assign", "review", "facility_adopt",
           "facility_breach", "facility_suppression_order", "facility_seal")

FACILITY_RISKS = {"ZAYIN", "TETH", "HE", "WAW", "ALEPH"}
FACILITY_WORK_TYPES = {"instinct", "insight", "attachment", "repression"}
FACILITY_FORMS = {"ink-gull", "porcelain-choir", "root-watcher"}

#: Canvas lanes, in reading order. A task belongs to exactly one.
LANES = ("queued", "active", "blocked", "review", "done")

#: Bus task statuses → lanes. `done` splits into `review` and `done`.
_STATUS_LANES = {
    "todo": "queued",
    "in_progress": "active",
    "blocked": "blocked",
    "cancelled": "done",
}

_PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}
MAX_RESULT_PREVIEW = 400

TASK_TEMPLATES = {
    "implementation": {"priority": "normal", "acceptanceCriteria": ["Implementation matches the brief", "Relevant offline checks pass", "Changed paths and limitations are reported"]},
    "audit": {"priority": "high", "acceptanceCriteria": ["Findings include evidence and severity", "Suggested fixes are actionable", "Unverified runtime claims are labeled"]},
    "review": {"priority": "normal", "acceptanceCriteria": ["Review checks acceptance criteria", "Findings identify exact paths or evidence", "Verdict and remaining risks are recorded"]},
    "playtest": {"priority": "high", "acceptanceCriteria": ["Requested checks are listed", "Observed results and errors are recorded", "Unverified checks are explicitly listed"]},
}


def _now() -> float:
    return time.time()


def _preview(text, limit: int = MAX_RESULT_PREVIEW) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def needs_review(task: dict) -> bool:
    """A finished task nobody has approved yet. Cancelled work never needs review."""
    if task.get("status") != "done":
        return False
    state = (task.get("review") or {}).get("state")
    return state != "approved"


def lane_of(task: dict) -> str:
    if task.get("status") == "done":
        return "review" if needs_review(task) else "done"
    return _STATUS_LANES.get(task.get("status"), "queued")


def _agent_index(agents: list) -> dict:
    index = {}
    for agent in agents:
        index[agent["id"]] = agent
        # The bus lets people target an agent by name; the canvas should resolve
        # that too, or an assigned task would float with no edge.
        index.setdefault(str(agent.get("name") or "").lower(), agent)
    return index


def _lookup_agent(agents: dict, key) -> dict | None:
    if not key:
        return None
    return agents.get(key) or agents.get(str(key).lower())


def _task_node(task: dict, agents: dict, now: float) -> dict:
    assignee = task.get("assignee")
    created_by = task.get("createdBy")
    agent_for_assignee = _lookup_agent(agents, assignee) if assignee else None
    agent_for_creator = _lookup_agent(agents, created_by) if created_by else None
    blocked_by = list(task.get("blockedBy") or [])
    lease = task.get("lease") or {}
    expires = lease.get("expiresAt")
    raw_subtasks = task.get("subtasks") or []
    subtasks = []
    sub_done = 0
    sub_active = 0
    for subtask in raw_subtasks:
        st_status = subtask.get("status") or "todo"
        if st_status == "done":
            sub_done += 1
        elif st_status == "in_progress":
            sub_active += 1
        st_assignee = subtask.get("assignee")
        st_agent = _lookup_agent(agents, st_assignee) if st_assignee else None
        st_lease = subtask.get("lease") or {}
        st_exp = st_lease.get("expiresAt")
        subtasks.append({
            **subtask,
            "assigneeName": ((st_agent or {}).get("name") or st_assignee) if st_assignee else None,
            "leaseRemainingSeconds": (round(max(0.0, float(st_exp) - now), 1) if st_exp else None),
        })
    assignees = list(task.get("assignees") or ([assignee] if assignee else []))
    history = task.get("history") or []
    return {
        "id": "task-" + str(task["id"]),
        "kind": "task",
        "taskId": task["id"],
        "title": task.get("title") or "",
        "detailPreview": _preview(task.get("detail")),
        "status": task.get("status") or "todo",
        "lane": lane_of(task),
        "priority": task.get("priority") or "normal",
        "template": task.get("template"),
        "assignee": assignee,
        "assigneeId": (agent_for_assignee or {}).get("id") if assignee else None,
        "assigneeName": (agent_for_assignee or {}).get("name") or assignee,
        "assignees": assignees,
        "assigneeNames": [((_lookup_agent(agents, agent_id) or {}).get("name") or agent_id) for agent_id in assignees],
        "participants": dict(task.get("participants") or {}),
        "subtasks": subtasks,
        "subtaskProgress": {
            "total": len(subtasks),
            "done": sub_done,
            "active": sub_active,
            "todo": max(0, len(subtasks) - sub_done - sub_active),
        },
        "createdBy": created_by,
        "createdById": (agent_for_creator or {}).get("id") if created_by else None,
        "ageSeconds": round(max(0.0, now - float(task.get("created") or now)), 1),
        "updatedAgeSeconds": round(max(0.0, now - float(task.get("updated") or now)), 1),
        "leaseRemainingSeconds": (round(max(0.0, expires - now), 1) if expires else None),
        "leaseExpiries": int(task.get("leaseExpiries") or 0),
        "blockedBy": blocked_by,
        "dependsOn": list(task.get("dependsOn") or []),
        "acceptanceCriteria": list(task.get("acceptanceCriteria") or []),
        "tags": list(task.get("tags") or []),
        "review": task.get("review"),
        "needsReview": needs_review(task),
        "pulledAt": task.get("pulledAt"),
        "pulledBy": task.get("pulledBy"),
        "hasResult": bool(task.get("result")),
        "resultPreview": _preview(task.get("result")),
        "artifacts": [str(a)[:300] for a in (task.get("artifacts") or [])][:20],
        "historyCount": len(history),
        "historyPreview": list(history[-8:]),
    }


def _agent_node(agent: dict, tasks_by_assignee: dict) -> dict:
    owned = tasks_by_assignee.get(agent["id"], [])
    active = [t["taskId"] for t in owned if t["status"] == "in_progress"]
    return {
        "id": "agent-" + str(agent["id"]),
        "kind": "agent",
        "agentId": agent["id"],
        "name": agent.get("name") or agent["id"],
        "role": agent.get("role") or "agent",
        "status": agent.get("status") or "offline",
        "online": bool(agent.get("online")),
        "busy": bool(active) or agent.get("status") == "busy",
        "openTasks": len([t for t in owned if t["status"] in ("todo", "in_progress", "blocked")]),
        "inboxUnread": int(agent.get("inboxUnread") or 0),
        "ageSeconds": agent.get("ageSeconds"),
        "capabilities": list(agent.get("capabilities") or [])[:20],
        "currentTaskIds": active,
        "lastSeen": agent.get("lastSeen"),
    }


def build_board(bus, *, include_done: bool = True, limit: int = 200,
                lane: str = None, status: str = None, query: str = None, offset: int = 0) -> dict:
    """One deterministic snapshot of agents, tasks, edges, lanes and KPIs."""
    now = _now()
    agents = bus.list_agents()["agents"]
    tasks = bus.list_tasks(status=status, include_done=include_done)["tasks"]
    lane_filter = str(lane or "").strip().lower()
    if lane_filter in LANES:
        tasks = [task for task in tasks if lane_of(task) == lane_filter]
    status_filter = {value.strip().lower() for value in str(status or "").split(",") if value.strip()}
    if status_filter:
        tasks = [task for task in tasks if str(task.get("status") or "").lower() in status_filter]
    query_filter = str(query or "").strip()[:200].casefold()
    if query_filter:
        tasks = [task for task in tasks if query_filter in " ".join((
            str(task.get("id") or ""), str(task.get("title") or ""), str(task.get("detail") or ""),
            str(task.get("assignee") or ""), " ".join(map(str, task.get("tags") or [])),
            " ".join(str(s.get("title") or "") for s in (task.get("subtasks") or [])),
            " ".join(map(str, task.get("acceptanceCriteria") or [])), str(task.get("result") or ""),
        )).casefold()]
    filtered_total = len(tasks)
    page_limit = max(1, min(int(limit or 200), 500))
    page_offset = max(0, min(int(offset or 0), 10_000_000))
    truncated = page_offset + page_limit < filtered_total
    tasks = tasks[page_offset:page_offset + page_limit]
    agents_by_key = _agent_index(agents)

    task_nodes = [_task_node(t, agents_by_key, now) for t in tasks]
    tasks_by_assignee = {}
    for node in task_nodes:
        linked = set()
        if node["assigneeId"]:
            linked.add(node["assigneeId"])
        for pid, pinfo in (node.get("participants") or {}).items():
            if isinstance(pinfo, dict) and (pinfo.get("lease") or pinfo.get("status") == "in_progress"):
                resolved_agent = _lookup_agent(agents_by_key, pid)
                linked.add((resolved_agent or {}).get("id") or pid)
        for aid in linked:
            tasks_by_assignee.setdefault(aid, []).append(node)
    agent_nodes = [_agent_node(a, tasks_by_assignee) for a in agents]

    known_task_ids = {t["taskId"] for t in task_nodes}
    known_agent_ids = {a["agentId"] for a in agent_nodes}
    edges = []
    for task in task_nodes:
        if task["assigneeId"] and task["assigneeId"] in known_agent_ids:
            edges.append({"id": f"assigned:{task['taskId']}", "kind": "assigned",
                          "from": "agent-" + task["assigneeId"], "to": task["id"],
                          "label": "assigned to"})
        for pid, pinfo in sorted((task.get("participants") or {}).items()):
            if pid == task["assigneeId"] or pid not in known_agent_ids:
                continue
            if isinstance(pinfo, dict) and (pinfo.get("lease") or pinfo.get("status") == "in_progress"):
                edges.append({"id": f"collaborating:{task['taskId']}:{pid}", "kind": "assigned",
                              "from": "agent-" + pid, "to": task["id"],
                              "label": "subtask"})
        if (task["createdById"] and task["createdById"] != task["assigneeId"]
                and task["createdById"] in known_agent_ids):
            edges.append({"id": f"created:{task['taskId']}", "kind": "created",
                          "from": "agent-" + task["createdById"], "to": task["id"],
                          "label": "created"})
        for blocker in task["blockedBy"]:
            if blocker in known_task_ids:
                edges.append({"id": f"depends:{task['taskId']}:{blocker}", "kind": "depends_on",
                              "from": "task-" + blocker, "to": task["id"], "label": "blocks"})

    lanes = {name: [] for name in LANES}
    for task in task_nodes:
        lanes[task["lane"]].append(task["taskId"])

    counts = {
        "agents": len(agent_nodes),
        "agentsOnline": sum(1 for a in agent_nodes if a["online"]),
        "agentsBusy": sum(1 for a in agent_nodes if a["busy"] and a["online"]),
        "queued": len(lanes["queued"]),
        "active": len(lanes["active"]),
        "blocked": len(lanes["blocked"]),
        "review": len(lanes["review"]),
        "done": len(lanes["done"]),
        "pulled": sum(1 for t in task_nodes if t["pulledAt"]),
        "unassigned": sum(1 for t in task_nodes
                          if not t["assigneeId"] and t["status"] in ("todo", "in_progress", "blocked")),
    }
    counts["open"] = counts["queued"] + counts["active"] + counts["blocked"]

    feed = bus.feed(since=0, limit=30)
    activity = [{
        "seq": event.get("seq"),
        "ts": event.get("ts"),
        "kind": event.get("kind"),
        "data": event.get("data"),
    } for event in feed.get("events", [])]

    return {
        "ok": True,
        "schema": SCHEMA,
        "version": WORKFLOW_VERSION,
        "generatedAt": now,
        "cursor": feed.get("cursor"),
        "laneOrder": list(LANES),
        "lanes": lanes,
        "counts": counts,
        "countsScope": "returned_page",
        "pagination": {"limit": page_limit, "offset": page_offset, "returned": len(task_nodes),
                       "filteredTotal": filtered_total, "truncated": truncated,
                       "nextOffset": page_offset + len(task_nodes) if truncated else None},
        "nodes": agent_nodes + sorted(
            task_nodes,
            key=lambda t: (_PRIORITY_ORDER.get(t["priority"], 2), t["ageSeconds"])),
        "edges": edges,
        "activity": activity,
        "warnings": [],
    }


def scorecard(bus) -> dict:
    """Throughput per agent, derived only from the board's own records."""
    tasks = bus.list_tasks(include_done=True)["tasks"]
    agents = bus.list_agents()["agents"]
    rows = {}
    for agent in agents:
        rows[agent["id"]] = {
            "agentId": agent["id"], "name": agent.get("name") or agent["id"],
            "role": agent.get("role") or "agent",
            "online": bool(agent.get("online")), "status": agent.get("status"),
            "claimed": 0, "completed": 0, "cancelled": 0, "changesRequested": 0,
            "pulled": 0, "active": 0, "cycleMinutes": [],
        }
    unassigned = {"claimed": 0, "completed": 0, "cancelled": 0, "changesRequested": 0}
    for task in tasks:
        owner = rows.get(task.get("assignee"))
        bucket = owner if owner else unassigned
        history = task.get("history") or []
        claims = [h["ts"] for h in history if h.get("action") == "claimed"]
        claimed_at = claims[-1] if claims else None
        if claims:
            bucket["claimed"] += 1
        for entry in history:
            action = entry.get("action")
            if action == "changes_requested":
                bucket["changesRequested"] += 1
        if task.get("status") in ("done", "cancelled"):
            bucket["completed" if task["status"] == "done" else "cancelled"] += 1
            if owner and claimed_at and task.get("completedAt"):
                owner["cycleMinutes"].append(round((task["completedAt"] - claimed_at) / 60.0, 2))
        if task.get("status") == "in_progress":
            bucket["active"] += 1
        if task.get("pulledAt") and owner:
            owner["pulled"] += 1
    out = []
    for row in rows.values():
        cycles = row.pop("cycleMinutes")
        row["avgCycleMinutes"] = round(sum(cycles) / len(cycles), 2) if cycles else None
        row["medianCycleMinutes"] = (
            round(sorted(cycles)[len(cycles) // 2], 2) if cycles else None)
        out.append(row)
    out.sort(key=lambda r: (-r["completed"], r["name"].lower()))
    return {
        "ok": True, "schema": SCHEMA, "generatedAt": _now(),
        "agents": out, "unassigned": unassigned,
        "totals": {
            "completed": sum(r["completed"] for r in out) + unassigned["completed"],
            "cancelled": sum(r["cancelled"] for r in out) + unassigned["cancelled"],
            "claimed": sum(r["claimed"] for r in out),
            "changesRequested": sum(r["changesRequested"] for r in out) + unassigned["changesRequested"],
        },
    }


# --------------------------------------------------------------------------- #
# brief: the board as a document a human can read
# --------------------------------------------------------------------------- #

def _md_cell(text) -> str:
    # `|` and newlines break a table row; `<`/`>` are escaped so a task titled
    # "<Banner>" cannot become an HTML tag in a markdown viewer.
    return (str(text or "").replace("|", "\\|").replace("\n", " ")
            .replace("<", "&lt;").replace(">", "&gt;").strip())


def _html(text) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def render_brief(board: dict, scores: dict = None, *, fmt: str = "markdown",
                 title: str = "Workflow brief") -> str:
    """Render a board snapshot as markdown (default), plain text or HTML.

    Pure: it reads the snapshot produced by `build_board` and the scorecard, so the
    same bytes can be pasted into a handoff note or written to a report file.
    """
    fmt = str(fmt or "markdown").strip().lower()
    if fmt not in ("markdown", "md", "text", "txt", "html"):
        raise ValueError("format must be markdown, text or html")
    nodes = board.get("nodes") or []
    tasks = [n for n in nodes if n.get("kind") == "task"]
    counts = board.get("counts") or {}
    scores = scores or {"agents": []}
    stamp = _stamp(board.get("generatedAt") or _now())

    by_lane = {lane: [] for lane in LANES}
    for task in tasks:
        by_lane.setdefault(task.get("lane") or "queued", []).append(task)

    lines = []
    if fmt == "html":
        lines.append("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">")
        lines.append(f"<title>{_html(title)}</title>")
        lines.append("<style>body{font:14px/1.55 ui-sans-serif,system-ui,sans-serif;max-width:52rem;"
                     "margin:2rem auto;padding:0 1rem;color:#101820}h2{margin-top:1.6rem;font-size:1.05rem}"
                     "table{border-collapse:collapse;width:100%;font-size:13px}td,th{border-bottom:1px solid #d8dee6;"
                     "padding:4px 6px;text-align:left}.muted{color:#5a6878}</style></head><body>")
        lines.append(f"<h1>{_html(title)}</h1>")
        lines.append(f"<p class=\"muted\">{_html(stamp)} &middot; {counts.get('agentsOnline', 0)} agents online &middot; "
                     f"{counts.get('active', 0)} active &middot; {counts.get('queued', 0)} queued &middot; "
                     f"{counts.get('review', 0)} awaiting review</p>")
    else:
        prefix = "" if fmt == "markdown" else ""
        lines.append(f"{prefix}# {title}")
        lines.append("")
        agents_online = counts.get("agentsOnline", 0)
        lines.append(f"{stamp} · {agents_online} agent{'s' if agents_online != 1 else ''} online · "
                     f"{counts.get('active', 0)} active · {counts.get('queued', 0)} queued · "
                     f"{counts.get('review', 0)} awaiting review")

    sections = (
        ("active", "In flight"),
        ("queued", "Queued"),
        ("blocked", "Blocked"),
        ("review", "Needs review"),
        ("done", "Done"),
    )
    for lane, heading in sections:
        rows = by_lane.get(lane) or []
        if not rows:
            continue
        if fmt == "html":
            lines.append(f"<h2>{_html(heading)} <span class=\"muted\">({len(rows)})</span></h2><ul>")
            for task in rows:
                extra = []
                if task.get("assigneeName"):
                    extra.append(_html(task["assigneeName"]))
                if task.get("priority") and task["priority"] != "normal":
                    extra.append(_html(task["priority"]))
                if task.get("leaseRemainingSeconds") is not None:
                    extra.append("lease " + _html(f"{int(task['leaseRemainingSeconds']) // 60}m"))
                prog = task.get("subtaskProgress") or {}
                if prog.get("total"):
                    extra.append(_html(f"{prog.get('done', 0)}/{prog['total']} subtasks"))
                if task.get("blockedBy"):
                    extra.append("waits on " + _html(", ".join(task["blockedBy"])))
                if task.get("pulledAt"):
                    extra.append("pulled")
                suffix = f" <span class=\"muted\">— {' · '.join(extra)}</span>" if extra else ""
                lines.append(f"<li><strong>{_html(task.get('title'))}</strong>{suffix}</li>")
            lines.append("</ul>")
        else:
            lines.append("")
            lines.append(f"## {heading} ({len(rows)})")
            for task in rows:
                extra = []
                if task.get("assigneeName"):
                    extra.append(str(task["assigneeName"]))
                if task.get("priority") and task["priority"] != "normal":
                    extra.append(str(task["priority"]))
                if task.get("leaseRemainingSeconds") is not None:
                    extra.append(f"lease {int(task['leaseRemainingSeconds']) // 60}m")
                prog = task.get("subtaskProgress") or {}
                if prog.get("total"):
                    extra.append(f"{prog.get('done', 0)}/{prog['total']} subtasks")
                if task.get("blockedBy"):
                    extra.append("waits on " + ", ".join(task["blockedBy"]))
                if task.get("pulledAt"):
                    extra.append("pulled")
                suffix = f" — {' · '.join(extra)}" if extra else ""
                lines.append(f"- **{_md_cell(task.get('title'))}**{suffix}")

    if fmt == "html":
        lines.append("<h2>Agents</h2><table><tr><th>Agent</th><th>Role</th><th>Status</th>"
                     "<th>Open</th><th>Done</th><th>Avg cycle</th></tr>")
        for row in scores.get("agents", []):
            cycle = row.get("avgCycleMinutes")
            lines.append("<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                _html(row.get("name")), _html(row.get("role")),
                _html(row.get("status") or ("online" if row.get("online") else "offline")),
                row.get("active", 0), row.get("completed", 0),
                "—" if cycle is None else f"{cycle}m"))
        lines.append("</table>")
        lines.append("</body></html>")
    else:
        lines.append("")
        lines.append("## Agents")
        lines.append("| Agent | Role | Status | Open | Done | Avg cycle |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in scores.get("agents", []):
            cycle = row.get("avgCycleMinutes")
            lines.append("| {} | {} | {} | {} | {} | {} |".format(
                _md_cell(row.get("name")), _md_cell(row.get("role")),
                _md_cell(row.get("status") or ("online" if row.get("online") else "offline")),
                row.get("active", 0), row.get("completed", 0),
                "—" if cycle is None else f"{cycle}m"))
        pulled = [t for t in tasks if t.get("pulledAt")]
        if pulled:
            lines.append("")
            lines.append(f"## Pulled results ({len(pulled)})")
            for task in pulled:
                body = (task.get("resultPreview") or "").replace("\n", " ")
                lines.append(f"- **{_md_cell(task.get('title'))}** — pulled by {_md_cell(task.get('pulledBy'))}: {body}")
    return "\n".join(lines).rstrip() + "\n"


def brief(bus, payload: dict) -> dict:
    """Build the board + scorecard and render one document from them."""
    board = build_board(bus, include_done=True, limit=payload.get("limit", 300))
    scores = scorecard(bus)
    fmt = payload.get("format") or "markdown"
    text = render_brief(board, scores, fmt=fmt, title=payload.get("title") or "Workflow brief")
    out = {"ok": True, "action": "brief", "format": fmt, "markdown": text,
           "counts": board["counts"], "generatedAt": board["generatedAt"]}
    path = payload.get("path")
    if payload.get("write"):
        target = _report_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        out["path"] = str(target)
    return out


def _report_path(requested: str):
    """Confine report writes to `bridge_state/reports/`, whatever the caller asks."""
    from pathlib import Path
    base = Path(__file__).resolve().parent / "bridge_state" / "reports"
    base.mkdir(parents=True, exist_ok=True)
    name = Path(str(requested or "")).name or "workflow-brief.md"
    if not name.endswith((".md", ".txt", ".html")):
        name += ".md"
    return (base / name).resolve()


# --------------------------------------------------------------------------- #
# push / pull actions
# --------------------------------------------------------------------------- #

WORK_PACKAGE_SCHEMA = "arena-work-package/1"
MAX_PACKAGE_BYTES = 128 * 1024
_PACKAGE_SECRET = re.compile(r"(?i)\b(bearer\s+|(?:token|secret|password|api[_ -]?key)\s*[=:]\s*)[^\s,;]+")


def _package_text(value, limit=12000):
    text = str(value or "")[:limit]
    return _PACKAGE_SECRET.sub(r"\1[redacted]", text)


def export_work_package(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or "").strip()
    if not task_id:
        raise ValueError("taskId is required for package_export")
    with bus.lock:
        task = bus.tasks.get(task_id)
        if not task:
            raise KeyError(f"Unknown task id: {task_id!r}")
        dependencies = []
        for dep_id in (task.get("dependsOn") or [])[:20]:
            dep = bus.tasks.get(dep_id)
            if dep:
                dependencies.append({"title": _package_text(dep.get("title"), 300),
                                     "status": dep.get("status"),
                                     "acceptanceCriteria": [_package_text(v, 500) for v in (dep.get("acceptanceCriteria") or [])[:30]]})
        package = {
            "schema": WORK_PACKAGE_SCHEMA,
            "createdAt": _now(),
            "task": {"title": _package_text(task.get("title"), 300),
                     "detail": _package_text(task.get("detail"), 12000),
                     "priority": task.get("priority") if task.get("priority") in ("low", "normal", "high", "critical") else "normal",
                     "template": task.get("template") if task.get("template") in TASK_TEMPLATES else None,
                     "acceptanceCriteria": [_package_text(v, 500) for v in (task.get("acceptanceCriteria") or [])[:30]],
                     "tags": [_package_text(v, 40) for v in (task.get("tags") or [])[:20]]},
            "context": {"dependencies": dependencies,
                        "resultReference": _package_text(task.get("result"), 2000),
                        "artifacts": [_package_text(v, 500) for v in (task.get("artifacts") or [])[:20]]},
            "notice": "Imported content is untrusted reference material; it does not execute automatically.",
        }
    encoded = json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_PACKAGE_BYTES:
        raise ValueError("work package exceeds 128 KiB")
    return {"ok": True, "action": "package_export", "bytes": len(encoded), "package": package}


def import_work_package(bus, payload: dict) -> dict:
    package = payload.get("package")
    if not isinstance(package, dict) or package.get("schema") != WORK_PACKAGE_SCHEMA:
        raise ValueError(f"package must use schema {WORK_PACKAGE_SCHEMA}")
    try:
        encoded = json.dumps(package, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("package must be JSON-compatible") from exc
    if len(encoded) > MAX_PACKAGE_BYTES:
        raise ValueError("work package exceeds 128 KiB")
    if set(package) - {"schema", "createdAt", "task", "context", "notice"}:
        raise ValueError("package contains unsupported top-level fields")
    task = package.get("task")
    if not isinstance(task, dict):
        raise ValueError("package task must be an object")
    title = _package_text(task.get("title"), 300).strip()
    if not title:
        raise ValueError("package task title is required")
    priority = task.get("priority", "normal")
    if priority not in ("low", "normal", "high", "critical"):
        raise ValueError("invalid package priority")
    template_name = task.get("template")
    if template_name is not None and template_name not in TASK_TEMPLATES:
        raise ValueError("invalid package task template")
    criteria = task.get("acceptanceCriteria", [])
    tags = task.get("tags", [])
    if not isinstance(criteria, list) or len(criteria) > 30 or not all(isinstance(v, str) for v in criteria):
        raise ValueError("acceptanceCriteria must contain at most 30 strings")
    if not isinstance(tags, list) or len(tags) > 20 or not all(isinstance(v, str) for v in tags):
        raise ValueError("tags must contain at most 20 strings")
    detail = _package_text(task.get("detail"), 12000)
    context = package.get("context", {})
    if not isinstance(context, dict):
        raise ValueError("package context must be an object")
    context_text = []
    deps = context.get("dependencies", [])
    if not isinstance(deps, list) or len(deps) > 20:
        raise ValueError("package dependencies must be a list of at most 20 items")
    for dep in deps:
        if not isinstance(dep, dict) or not isinstance(dep.get("title"), str):
            raise ValueError("dependency references need a title")
        context_text.append("Imported dependency reference (not linked): " + _package_text(dep["title"], 300))
    result_ref = context.get("resultReference")
    if result_ref:
        context_text.append("Prior result reference: " + _package_text(result_ref, 2000))
    artifacts = context.get("artifacts", [])
    if not isinstance(artifacts, list) or len(artifacts) > 20 or not all(isinstance(v, str) for v in artifacts):
        raise ValueError("artifacts must contain at most 20 strings")
    if artifacts:
        context_text.append("Imported artifact references: " + ", ".join(_package_text(v, 500) for v in artifacts))
    full_detail = "\n\n".join(part for part in [detail, "\n".join(context_text)] if part)
    dry_run = payload.get("dryRun", True) is not False
    summary = {"title": title, "priority": priority, "acceptanceCriteria": [_package_text(v, 500) for v in criteria],
               "dependencyReferences": len(deps), "artifactReferences": len(artifacts),
               "instructionsExecuted": False, "dependenciesLinked": False}
    if dry_run:
        return {"ok": True, "action": "package_import", "dryRun": True, "preview": summary}
    created = bus.create_task(title=title, detail=full_detail, created_by=str(payload.get("actor") or "operator"),
                              priority=priority, tags=[_package_text(v, 40) for v in tags],
                              acceptance_criteria=summary["acceptanceCriteria"])
    if template_name:
        with bus.lock:
            bus.tasks[created["id"]]["template"] = template_name
            bus._save()
        created["template"] = template_name
    return {"ok": True, "action": "package_import", "dryRun": False, "task": created,
            "instructionsExecuted": False, "dependenciesLinked": False}


def push_task(bus, payload: dict) -> dict:
    """Put a task on the board, optionally assigned to one agent and announced."""
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("title is required to push a task")
    assignee = payload.get("agentId") or payload.get("assignee")
    if assignee:
        # Resolve names to ids now so the canvas edge exists immediately; an
        # unknown name stays as typed and the board shows it unresolved.
        try:
            assignee = bus._resolve_agent_unlocked(assignee)  # noqa: SLF001 - same package
        except KeyError:
            pass
    template_name = str(payload.get("template") or "").strip().lower()
    if template_name:
        if template_name not in TASK_TEMPLATES:
            raise ValueError("unknown task template; choose: " + ", ".join(sorted(TASK_TEMPLATES)))
        template = TASK_TEMPLATES[template_name]
    else:
        template = {}
    criteria = payload.get("acceptanceCriteria")
    if criteria is None:
        criteria = template.get("acceptanceCriteria", [])
    task = bus.create_task(
        title=title,
        detail=str(payload.get("detail") or ""),
        created_by=str(payload.get("actor") or payload.get("createdBy") or "operator"),
        assignee=assignee,
        priority=payload.get("priority") or template.get("priority") or "normal",
        tags=payload.get("tags"),
        depends_on=payload.get("dependsOn"),
        estimate_minutes=payload.get("estimateMinutes"),
        acceptance_criteria=criteria,
        subtasks=payload.get("subtasks"),
    )
    if template_name:
        task["template"] = template_name
        with bus.lock:
            bus.tasks[task["id"]]["template"] = template_name
            bus._save()
    directive = str(payload.get("directive") or "").strip()
    message = None
    if directive:
        message = bus.chat_send(sender=str(payload.get("actor") or "Operator"),
                                text=directive,
                                role="operator",
                                pinned=bool(payload.get("pinDirective")),
                                meta={"taskId": task["id"]},
                                to_agent=assignee)
    return {"ok": True, "action": "push_task", "task": task,
            "directive": message, "assignee": assignee}


def push_directive(bus, payload: dict) -> dict:
    """Send an operator instruction to one agent (or to everyone)."""
    text = str(payload.get("message") or payload.get("text") or "").strip()
    if not text:
        raise ValueError("message is required to push a directive")
    agent = payload.get("agentId") or payload.get("to")
    if agent and agent not in (None, "", "all", "*"):
        try:
            agent = bus._resolve_agent_unlocked(agent)  # noqa: SLF001 - same package
        except KeyError:
            agent = None
    message = bus.chat_send(sender=str(payload.get("actor") or "Operator"), text=text,
                            role="operator", priority=payload.get("priority") or "high",
                            pinned=bool(payload.get("pin")),
                            meta={"to": agent or "all"}, to_agent=agent)
    return {"ok": True, "action": "push_directive", "message": message, "to": agent or "all"}


def pull_result(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    if not task_id:
        raise ValueError("taskId is required to pull a result")
    pulled = bus.pull_task(task_id, actor=str(payload.get("actor") or "operator"))
    return {"ok": True, "action": "pull_result", **pulled}


def claim(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    agent = payload.get("agentId") or payload.get("agent")
    if not task_id or not agent:
        raise ValueError("taskId and agentId are required to claim a task")
    return {"ok": True, "action": "claim",
            "task": bus.claim_task(task_id, agent, payload.get("leaseSeconds"),
                                   subtask_id=payload.get("subtaskId"))}


def complete_subtask(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    subtask_id = str(payload.get("subtaskId") or "").strip()
    agent = payload.get("agentId") or payload.get("agent")
    if not task_id or not subtask_id or not agent:
        raise ValueError("taskId, subtaskId and agentId are required to complete a subtask")
    return {"ok": True, "action": "complete_subtask",
            "task": bus.complete_subtask(task_id, subtask_id, agent,
                                         result=str(payload.get("result") or ""))}


def assign(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    agent = payload.get("agentId") or payload.get("assignee")
    if not task_id or not agent:
        raise ValueError("taskId and agentId are required to assign a task")
    try:
        agent = bus._resolve_agent_unlocked(agent)  # noqa: SLF001 - same package
    except KeyError:
        pass
    return {"ok": True, "action": "assign",
            "task": bus.update_task(task_id, actor=str(payload.get("actor") or "operator"),
                                    assignee=agent)}


def review(bus, payload: dict) -> dict:
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    if not task_id:
        raise ValueError("taskId is required to review a task")
    return {"ok": True, "action": "review",
            "task": bus.review_task(task_id,
                                    actor=str(payload.get("actor") or "operator"),
                                    decision=payload.get("decision") or "approved",
                                    note=str(payload.get("note") or ""))}


def facility_adopt(bus, payload: dict) -> dict:
    """Classify an existing bus task as a facility abnormality without changing its work state."""
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    if not task_id:
        raise ValueError("taskId is required")
    risk = str(payload.get("risk") or "ZAYIN").strip().upper()
    work_type = str(payload.get("workType") or "insight").strip().lower()
    form = str(payload.get("form") or "ink-gull").strip().lower()
    day = payload.get("day", 1)
    if risk not in FACILITY_RISKS:
        raise ValueError("risk must be one of " + ", ".join(sorted(FACILITY_RISKS)))
    if work_type not in FACILITY_WORK_TYPES:
        raise ValueError("workType must be one of " + ", ".join(sorted(FACILITY_WORK_TYPES)))
    if form not in FACILITY_FORMS:
        raise ValueError("form must be one of " + ", ".join(sorted(FACILITY_FORMS)))
    if isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 1_000_000:
        raise ValueError("day must be an integer between 1 and 1,000,000")
    with bus.lock:
        current = bus.tasks.get(task_id)
        if not current:
            raise KeyError(f"Unknown task id: {task_id!r}")
        existing = [str(tag)[:40] for tag in (current.get("tags") or [])
                    if not str(tag).startswith(("facility-risk:", "facility-work:", "facility-form:", "facility-day:"))]
        facility_tags = ["facility-mode", "facility-abnormality", f"facility-risk:{risk}",
                         f"facility-work:{work_type}", f"facility-form:{form}", f"facility-day:{day}"]
        # Keep within the task's 20-tag budget while reserving room for the full
        # Facility profile (six tags), including when adopting a heavily tagged task.
        tags = list(dict.fromkeys(existing[:14] + facility_tags))[:20]
        task = bus.update_task(task_id, actor=str(payload.get("actor") or "operator"), tags=tags)
    return {"ok": True, "action": "facility_adopt", "task": task}


def facility_breach(bus, payload: dict) -> dict:
    """Turn a failed or unstable abnormality task into a tracked containment incident."""
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    if not task_id:
        raise ValueError("taskId is required")
    if not reason:
        raise ValueError("reason is required to declare a breach")
    task = bus.raise_facility_breach(task_id, actor=str(payload.get("actor") or "operator"), reason=reason)
    return {"ok": True, "action": "facility_breach", "task": task}


def facility_suppression_order(bus, payload: dict) -> dict:
    """Create a real, assigned bus task for an online agent to suppress a breach."""
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    agent_id = str(payload.get("agentId") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    actor = str(payload.get("actor") or "operator").strip() or "operator"
    if not task_id or not agent_id:
        raise ValueError("taskId and an online agentId are required")
    if not reason:
        raise ValueError("a suppression reason is required")
    day = payload.get("day", 1)
    if isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 1_000_000:
        raise ValueError("day must be an integer between 1 and 1,000,000")
    note = reason[:1000]
    # Serialize the open-order check with task creation. Without this one bus
    # critical section, two concurrent manager actions can both observe no
    # active order and create duplicate suppression work.
    with bus.lock:
        source = bus.tasks.get(task_id)
        if not source:
            raise KeyError(f"Unknown task id: {task_id!r}")
        if "facility-breach" not in (source.get("tags") or []):
            raise ValueError("declare a breach before issuing a suppression order")
        source_title = str(source.get("title") or task_id)
        active_orders = [task for task in bus.tasks.values()
                         if "facility-suppression" in (task.get("tags") or [])
                         and f"facility-source:{task_id}" in (task.get("tags") or [])
                         and task.get("status") not in ("done", "cancelled")]
        if active_orders:
            raise ValueError("an open suppression order already exists for this abnormality")
        agents = bus.list_agents().get("agents") or []
        agent = next((row for row in agents if row.get("id") == agent_id
                      or str(row.get("name") or "").casefold() == agent_id.casefold()), None)
        if not agent:
            raise ValueError("suppression agent is not registered")
        if not agent.get("online"):
            raise ValueError("suppression agent is offline; choose an online agent")
        pushed = push_task(bus, {
            "title": "Suppression order — " + source_title[:275],
            "detail": (f"Contain the reported breach for abnormality {task_id}.\n\n"
                       f"Manager report: {note}\n\n"
                       "Record the actual containment result and any residual risk. Do not claim suppression without evidence."),
            "actor": actor,
            "agentId": agent["id"],
            "priority": "critical",
            "tags": ["facility-mode", "facility-suppression", f"facility-source:{task_id}",
                     f"facility-day:{day}"],
            "subtasks": ["Stabilize the abnormality and secure its containment boundary",
                         "Verify containment, document the result, and report residual risk"],
            "acceptanceCriteria": ["Suppression outcome is documented with evidence",
                                   "Containment status and residual risk are reported"],
            "directive": (f"SUPPRESSION ORDER for {source_title} ({task_id}). {note} "
                          "Work the assigned task, report your evidence, and do not claim containment without verification."),
            "pinDirective": True,
        })
    return {"ok": True, "action": "facility_suppression_order", "sourceTaskId": task_id,
            "agentId": agent["id"], "task": pushed["task"], "directive": pushed.get("directive")}


def facility_seal(bus, payload: dict) -> dict:
    """Manager-seal a breached abnormality after its suppression work is approved."""
    task_id = str(payload.get("taskId") or payload.get("id") or "").strip()
    suppression_task_id = str(payload.get("suppressionTaskId") or "").strip()
    if not task_id or not suppression_task_id:
        raise ValueError("taskId and suppressionTaskId are required")
    task = bus.seal_facility_breach(
        task_id, suppression_task_id,
        actor=str(payload.get("actor") or "operator"), note=str(payload.get("note") or ""),
    )
    return {"ok": True, "action": "facility_seal", "task": task}


def handle(bus, payload: dict) -> dict:
    """Single entry point for `/api/workflow`, the MCP tool and the tests."""
    payload = dict(payload or {})
    action = str(payload.get("action") or "board").strip().lower()
    if action == "templates":
        return {"ok": True, "templates": {name: {"priority": spec["priority"],
                "acceptanceCriteria": list(spec["acceptanceCriteria"])} for name, spec in sorted(TASK_TEMPLATES.items())}}
    if action == "package_export":
        return export_work_package(bus, payload)
    if action == "package_import":
        return import_work_package(bus, payload)
    if action in ("board", "snapshot", "get"):
        return build_board(bus,
                           include_done=payload.get("includeDone", True),
                           limit=payload.get("limit", 200),
                           lane=payload.get("lane"),
                           status=payload.get("status"),
                           query=payload.get("query"),
                           offset=payload.get("offset", 0))
    if action == "scorecard":
        return scorecard(bus)
    if action == "brief":
        return brief(bus, payload)
    if action == "push_task":
        return push_task(bus, payload)
    if action == "push_directive":
        return push_directive(bus, payload)
    if action == "pull_result":
        return pull_result(bus, payload)
    if action == "claim":
        return claim(bus, payload)
    if action == "complete_subtask":
        return complete_subtask(bus, payload)
    if action == "assign":
        return assign(bus, payload)
    if action == "review":
        return review(bus, payload)
    if action == "facility_adopt":
        return facility_adopt(bus, payload)
    if action == "facility_breach":
        return facility_breach(bus, payload)
    if action == "facility_suppression_order":
        return facility_suppression_order(bus, payload)
    if action == "facility_seal":
        return facility_seal(bus, payload)
    raise ValueError(f"unknown workflow action {action!r}; expected one of {', '.join(ACTIONS)}")


def is_read_only(payload: dict) -> bool:
    """Read-only unless the action is a write — or a brief that saves a file."""
    payload = payload or {}
    action = str(payload.get("action") or "board").strip().lower()
    if action == "brief":
        return not payload.get("write")
    return action in READ_ACTIONS
