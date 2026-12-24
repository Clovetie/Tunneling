#!/usr/bin/env python3
"""
test_workflow_core.py — v6.5 workflow canvas: model, push/pull loop and HTTP surface.

Covers:
  1. `workflow_core.build_board` — nodes, lanes, edges, KPIs, activity, determinism.
  2. The push/pull loop against a real `AgentBus`: push_task (+directive), assign,
     claim, pull_result, review approve / changes_requested, and the refusals.
  3. `scorecard` — claimed/completed/changes-requested counts and cycle time.
  4. `render_brief` — markdown/text/HTML escaping, path-confined report writes.
  5. `GET/POST /api/workflow` — read vs write scopes, read-only Inspector mode,
     error mapping (400/404) and the audit/metric side effects.
  6. MCP wiring — both tools listed, read-only classification per action, and a
     tools/call round trip through the in-process dispatcher.
"""

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from bus_core import AgentBus
import workflow_core as wf
from mcp_core import BridgeClient, TOOL_SPECS, execute_tool, is_tool_call_read_only
from server import BridgeState, create_http_server

HERE = Path(__file__).resolve().parent


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class WorkflowBusFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-wf-")
        self.bus = AgentBus(Path(self.tmp) / "bus.json")
        self.builder = self.bus.register_agent("Builder", "builder", capabilities=["luau", "ui"])
        self.qa = self.bus.register_agent("QA", "qa")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def push(self, **kwargs):
        payload = {"action": "push_task", "actor": "operator"}
        payload.update(kwargs)
        return wf.handle(self.bus, payload)


class TestFacilitySubtasks(WorkflowBusFixture):
    def test_multiple_agents_claim_distinct_subtasks_and_completion_is_persisted(self):
        task = self.bus.create_task("Containment review", subtasks=["Inspect logs", {"title": "Check chamber", "detail": "Visual inspection"}])
        self.bus.claim_task(task["id"], self.builder["id"], lease_seconds=60)
        self.bus.claim_task(task["id"], self.qa["id"], lease_seconds=60)
        live = self.bus.tasks[task["id"]]
        self.assertEqual(len({p["activeSubtaskId"] for p in live["participants"].values()}), 2)
        self.assertEqual(len(live["assignees"]), 2)
        qa_subtask = live["participants"][self.qa["id"]]["activeSubtaskId"]
        primary_lease = dict(live["lease"])
        qa_lease = dict(live["participants"][self.qa["id"]]["lease"])
        renewed = self.bus.renew_task(task["id"], self.qa["id"], lease_seconds=120)
        self.assertEqual(renewed["lease"], primary_lease, "participant renewal must not alter primary lease")
        self.assertGreater(renewed["participants"][self.qa["id"]]["lease"]["expiresAt"], qa_lease["expiresAt"])
        self.bus.release_task(task["id"], self.qa["id"], note="handoff")
        released = self.bus.tasks[task["id"]]
        self.assertEqual(released["lease"], primary_lease, "participant release must not release the major task")
        self.assertNotIn(self.qa["id"], released["participants"])
        self.bus.claim_task(task["id"], self.qa["id"], lease_seconds=60, subtask_id=qa_subtask)
        self.bus.complete_subtask(task["id"], qa_subtask, self.qa["id"], "Inspection recorded")
        board_node = next(n for n in wf.build_board(self.bus)["nodes"] if n.get("taskId") == task["id"])
        self.assertEqual(board_node["subtasks"][1]["status"], "done")
        self.assertEqual(board_node["subtasks"][1]["result"], "Inspection recorded")
        self.assertEqual(set(board_node["assigneeNames"]), {"Builder", "QA"})
        with self.assertRaisesRegex(ValueError, "subtasks remain unfinished"):
            self.bus.complete_task(task["id"], self.builder["id"])
        reloaded = AgentBus(Path(self.tmp) / "bus.json")
        self.assertEqual(reloaded.tasks[task["id"]]["subtasks"][1]["status"], "done")
        with self.assertRaises(ValueError):
            self.bus.complete_subtask(task["id"], qa_subtask, self.builder["id"])


class TestFacilityManagementLoop(WorkflowBusFixture):
    def test_adopt_breach_suppression_and_seal_are_real_bus_work(self):
        original = self.push(title="The Unfiled Bell", agentId=self.builder["id"],
                             tags=[f"legacy-{i}" for i in range(20)],
                             subtasks=["Read containment sensors"])["task"]
        self.bus.claim_task(original["id"], self.builder["id"], lease_seconds=90)
        adopted = wf.handle(self.bus, {"action": "facility_adopt", "taskId": original["id"],
            "risk": "HE", "workType": "repression", "form": "root-watcher", "day": 3})
        tags = adopted["task"]["tags"]
        self.assertIn("facility-abnormality", tags)
        self.assertIn("facility-risk:HE", tags)
        self.assertIn("facility-work:repression", tags)
        self.assertIn("facility-form:root-watcher", tags)
        self.assertIn("facility-day:3", tags)
        self.assertIn("legacy-0", tags)
        self.assertLessEqual(len(tags), 20, "adopting must reserve room inside the task's bounded tag list")

        breached = wf.handle(self.bus, {"action": "facility_breach", "taskId": original["id"],
            "reason": "Work result is unstable; the containment readout is contradictory.", "actor": "Director"})["task"]
        self.assertEqual(breached["status"], "blocked")
        self.assertEqual(breached["priority"], "critical")
        self.assertIsNone(breached["lease"])
        self.assertIsNone(breached["assignee"])
        self.assertEqual(breached["subtasks"][0]["status"], "todo")
        self.assertIn("facility-breach", breached["tags"])
        self.assertLessEqual(len(breached["tags"]), 20)
        with self.assertRaisesRegex(KeyError, "Unknown suppression task id"):
            wf.handle(self.bus, {"action": "facility_seal", "taskId": original["id"],
                                 "suppressionTaskId": "task-not-created"})

        issued = wf.handle(self.bus, {"action": "facility_suppression_order", "taskId": original["id"],
            "agentId": self.qa["id"], "reason": "Stabilize the chamber and report evidence.", "day": 3})
        order = issued["task"]
        self.assertEqual(order["assignee"], self.qa["id"])
        self.assertEqual(order["priority"], "critical")
        self.assertIn("facility-suppression", order["tags"])
        self.assertIn("facility-source:" + original["id"], order["tags"])
        self.assertTrue(issued["directive"]["pinned"])
        with self.assertRaisesRegex(ValueError, "completed and approved"):
            wf.handle(self.bus, {"action": "facility_seal", "taskId": original["id"],
                                 "suppressionTaskId": order["id"]})
        with self.assertRaisesRegex(ValueError, "open suppression order"):
            wf.handle(self.bus, {"action": "facility_suppression_order", "taskId": original["id"],
                "agentId": self.builder["id"], "reason": "Duplicate order"})

        for subtask in list(order["subtasks"]):
            self.bus.claim_task(order["id"], self.qa["id"], lease_seconds=90, subtask_id=subtask["id"])
            self.bus.complete_subtask(order["id"], subtask["id"], self.qa["id"], "Containment check recorded")
        self.bus.complete_task(order["id"], self.qa["id"], result="Suppression verified with a stable readout.")
        self.bus.review_task(order["id"], actor="Director", decision="approved", note="Evidence reviewed")
        sealed = wf.handle(self.bus, {"action": "facility_seal", "taskId": original["id"],
            "suppressionTaskId": order["id"], "actor": "Director", "note": "Seal verified."})["task"]
        self.assertEqual(sealed["status"], "done")
        self.assertIn("facility-contained", sealed["tags"])
        self.assertNotIn("facility-breach", sealed["tags"])
        self.assertLessEqual(len(sealed["tags"]), 20)
        self.assertEqual(sealed["review"], None)
        self.assertEqual(wf.lane_of(sealed), "review")
        self.bus.review_task(original["id"], actor="Director", decision="approved")
        node = next(n for n in wf.build_board(self.bus)["nodes"] if n.get("taskId") == original["id"])
        self.assertEqual(node["review"]["state"], "approved")

    def test_facility_breach_requires_adoption_and_rejects_duplicate_incidents(self):
        task = self.push(title="Unfiled active work", agentId=self.builder["id"])["task"]
        claimed = self.bus.claim_task(task["id"], self.builder["id"], lease_seconds=90)
        before = json.dumps(self.bus.tasks[task["id"]], sort_keys=True)
        with self.assertRaisesRegex(ValueError, "must be registered as a Facility abnormality"):
            wf.handle(self.bus, {"action": "facility_breach", "taskId": task["id"],
                                 "reason": "Unstable reading"})
        self.assertEqual(json.dumps(self.bus.tasks[task["id"]], sort_keys=True), before,
                         "rejecting an unfiled task must not alter its status, lease, or history")
        self.assertEqual(claimed["status"], "in_progress")

        wf.handle(self.bus, {"action": "facility_adopt", "taskId": task["id"],
                             "risk": "TETH", "workType": "insight", "form": "ink-gull", "day": 1})
        breached = wf.handle(self.bus, {"action": "facility_breach", "taskId": task["id"],
                                        "reason": "Unstable reading"})["task"]
        self.assertEqual(breached["status"], "blocked")
        self.assertIsNone(breached["lease"])
        after_breach = json.dumps(self.bus.tasks[task["id"]], sort_keys=True)
        with self.assertRaisesRegex(ValueError, "already has an open facility breach"):
            wf.handle(self.bus, {"action": "facility_breach", "taskId": task["id"],
                                 "reason": "Duplicate incident"})
        self.assertEqual(json.dumps(self.bus.tasks[task["id"]], sort_keys=True), after_breach,
                         "a duplicate incident must not append another report or disturb a handoff")

    def test_facility_actions_validate_fields_and_require_online_suppression_agents(self):
        task = self.push(title="A file")["task"]
        with self.assertRaisesRegex(ValueError, "risk must be"):
            wf.handle(self.bus, {"action": "facility_adopt", "taskId": task["id"], "risk": "OMEGA"})
        with self.assertRaisesRegex(ValueError, "workType must be"):
            wf.handle(self.bus, {"action": "facility_adopt", "taskId": task["id"], "workType": "luck"})
        wf.handle(self.bus, {"action": "facility_adopt", "taskId": task["id"]})
        wf.handle(self.bus, {"action": "facility_breach", "taskId": task["id"], "reason": "unexpected error"})
        with self.assertRaisesRegex(ValueError, "not registered"):
            wf.handle(self.bus, {"action": "facility_suppression_order", "taskId": task["id"],
                "agentId": "unknown", "reason": "Contain it"})
        offline = self.bus.register_agent("Expired suppression agent", "qa", ttl=1)
        with self.bus.lock:
            self.bus.agents[offline["id"]]["lastSeen"] = 0
        with self.assertRaisesRegex(ValueError, "offline"):
            wf.handle(self.bus, {"action": "facility_suppression_order", "taskId": task["id"],
                "agentId": offline["id"], "reason": "Contain it"})

    def test_concurrent_managers_cannot_create_duplicate_open_suppression_orders(self):
        task = self.push(title="Concurrent containment source")["task"]
        wf.handle(self.bus, {"action": "facility_adopt", "taskId": task["id"]})
        wf.handle(self.bus, {"action": "facility_breach", "taskId": task["id"], "reason": "Concurrent handoff"})
        barrier = threading.Barrier(2)
        outcomes = []
        result_lock = threading.Lock()

        def issue(agent_id):
            barrier.wait()
            try:
                result = wf.handle(self.bus, {"action": "facility_suppression_order", "taskId": task["id"],
                    "agentId": agent_id, "reason": "Stabilize the incident"})
                row = ("ok", result["task"]["id"])
            except ValueError as exc:
                row = ("error", str(exc))
            with result_lock:
                outcomes.append(row)

        workers = [threading.Thread(target=issue, args=(agent_id,))
                   for agent_id in (self.builder["id"], self.qa["id"])]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive(), "suppression-order request deadlocked")
        self.assertEqual(sum(1 for outcome in outcomes if outcome[0] == "ok"), 1)
        self.assertEqual(sum(1 for outcome in outcomes if outcome[0] == "error"), 1)
        self.assertIn("open suppression order", next(outcome[1] for outcome in outcomes if outcome[0] == "error"))
        linked = [candidate for candidate in self.bus.tasks.values()
                  if "facility-suppression" in candidate.get("tags", [])
                  and f"facility-source:{task['id']}" in candidate.get("tags", [])
                  and candidate.get("status") not in ("done", "cancelled")]
        self.assertEqual(len(linked), 1)


class TestBoardModel(WorkflowBusFixture):
    def test_board_has_lanes_edges_and_kpis(self):
        first = self.push(title="Build the HUD", agentId="Builder", priority="high",
                          tags=["ui"], directive="Start with health")["task"]
        second = self.push(title="Verify the HUD", agentId=self.qa["id"],
                           dependsOn=[first["id"]])["task"]
        self.bus.claim_task(first["id"], self.builder["id"])

        board = wf.build_board(self.bus)
        self.assertTrue(board["ok"])
        self.assertEqual(board["schema"], "arena-workflow/1")
        self.assertEqual(board["version"], "8.5.0")
        self.assertEqual(board["laneOrder"], ["queued", "active", "blocked", "review", "done"])
        self.assertEqual(board["counts"]["agents"], 2)
        self.assertEqual(board["counts"]["agentsOnline"], 2)
        self.assertEqual(board["counts"]["active"], 1)
        self.assertEqual(board["counts"]["queued"], 1)
        self.assertEqual(board["counts"]["open"], 2)

        self.assertEqual(board["lanes"]["active"], [first["id"]])
        self.assertEqual(board["lanes"]["queued"], [second["id"]])

        kinds = sorted(edge["kind"] for edge in board["edges"])
        self.assertEqual(kinds, ["assigned", "assigned", "depends_on"])
        self.assertEqual(board["lanes"]["active"][0], first["id"])

        nodes = {node["id"]: node for node in board["nodes"]}
        task = nodes["task-" + first["id"]]
        self.assertEqual(task["assigneeName"], "Builder")
        self.assertEqual(task["assigneeId"], self.builder["id"])
        self.assertIsNotNone(task["leaseRemainingSeconds"])
        self.assertEqual(task["tags"], ["ui"])
        self.assertEqual(nodes["agent-" + self.builder["id"]]["currentTaskIds"], [first["id"]])
        self.assertGreaterEqual(len(board["activity"]), 4)

    def test_push_task_resolves_agent_names_and_queues_unassigned(self):
        pushed = self.push(title="Polish copy", agentId="QA")
        self.assertEqual(pushed["task"]["assignee"], self.qa["id"])
        loose = self.push(title="Nobody yet")
        self.assertIsNone(loose["task"]["assignee"])
        board = wf.build_board(self.bus)
        self.assertEqual(board["counts"]["unassigned"], 1)

    def test_board_filters_lane_and_status(self):
        a = self.push(title="A", agentId="Builder")["task"]
        self.push(title="B")
        self.bus.claim_task(a["id"], self.builder["id"])
        only_active = wf.build_board(self.bus, lane="active")
        self.assertEqual([t["taskId"] for t in only_active["nodes"] if t["kind"] == "task"], [a["id"]])
        self.assertEqual(only_active["lanes"]["queued"], [])
        by_status = wf.build_board(self.bus, status="todo")
        self.assertEqual(len([t for t in by_status["nodes"] if t["kind"] == "task"]), 1)

    def test_board_is_deterministic_apart_from_the_clock(self):
        self.push(title="One", agentId="Builder")
        first = wf.build_board(self.bus)
        second = wf.build_board(self.bus)
        def keys(board):
            return [(n["id"], n.get("lane"), n.get("assigneeId")) for n in board["nodes"]]
        self.assertEqual(keys(first), keys(second))
        self.assertEqual(first["edges"], second["edges"])

    def test_limit_caps_tasks(self):
        for i in range(6):
            self.push(title=f"task {i}")
        board = wf.build_board(self.bus, limit=3)
        self.assertEqual(len([n for n in board["nodes"] if n["kind"] == "task"]), 3)


class TestPushPullLoop(WorkflowBusFixture):
    def test_pull_requires_a_finished_task(self):
        task = self.push(title="Build", agentId="Builder")["task"]
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "pull_result", "taskId": task["id"]})
        with self.assertRaises(KeyError):
            wf.handle(self.bus, {"action": "pull_result", "taskId": "task-missing"})

    def test_pull_returns_result_and_marks_the_board(self):
        task = self.push(title="Build", agentId="Builder")["task"]
        self.bus.claim_task(task["id"], self.builder["id"])
        self.bus.complete_task(task["id"], self.builder["id"], result="HUD is live",
                               artifacts=["StarterGui.HUD"])
        pulled = wf.handle(self.bus, {"action": "pull_result", "taskId": task["id"],
                                      "actor": "operator"})
        self.assertEqual(pulled["result"], "HUD is live")
        self.assertEqual(pulled["artifacts"], ["StarterGui.HUD"])
        self.assertEqual(pulled["pulledBy"], "operator")
        board = wf.build_board(self.bus)
        node = next(n for n in board["nodes"] if n["kind"] == "task")
        self.assertTrue(node["pulledAt"])
        self.assertEqual(board["counts"]["pulled"], 1)
        # Pulling twice is allowed (an operator re-copying the result) and updates the marker.
        again = wf.handle(self.bus, {"action": "pull_result", "taskId": task["id"], "actor": "reviewer"})
        self.assertEqual(again["pulledBy"], "reviewer")

    def test_review_approve_and_changes_requested(self):
        task = self.push(title="Build", agentId="Builder")["task"]
        self.bus.claim_task(task["id"], self.builder["id"])
        self.bus.complete_task(task["id"], self.builder["id"], result="done")
        self.assertEqual(wf.build_board(self.bus)["counts"]["review"], 1)

        reopened = wf.handle(self.bus, {"action": "review", "taskId": task["id"],
                                        "decision": "changes_requested", "note": "contrast"})
        self.assertEqual(reopened["task"]["status"], "todo")
        self.assertIsNone(reopened["task"]["lease"])
        self.assertEqual(reopened["task"]["review"]["state"], "changes_requested")
        self.assertEqual(wf.build_board(self.bus)["lanes"]["queued"], [task["id"]])

        # A reopened task can be claimed again, finished, and then approved.
        self.bus.claim_task(task["id"], self.builder["id"])
        self.bus.complete_task(task["id"], self.builder["id"], result="done again")
        approved = wf.handle(self.bus, {"action": "review", "taskId": task["id"],
                                       "decision": "approved", "note": "good"})
        self.assertEqual(approved["task"]["review"]["state"], "approved")
        self.assertEqual(wf.build_board(self.bus)["counts"]["review"], 0)
        self.assertEqual(wf.build_board(self.bus)["lanes"]["done"], [task["id"]])

    def test_review_refuses_unfinished_and_bad_decisions(self):
        task = self.push(title="Build")["task"]
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "review", "taskId": task["id"]})
        self.bus.claim_task(task["id"], self.builder["id"])
        self.bus.complete_task(task["id"], self.builder["id"], result="done")
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "review", "taskId": task["id"], "decision": "maybe"})

    def test_assign_and_claim(self):
        task = self.push(title="Unassigned work")["task"]
        assigned = wf.handle(self.bus, {"action": "assign", "taskId": task["id"], "agentId": "QA"})
        self.assertEqual(assigned["task"]["assignee"], self.qa["id"])
        claimed = wf.handle(self.bus, {"action": "claim", "taskId": task["id"],
                                       "agentId": self.qa["id"], "leaseSeconds": 60})
        self.assertEqual(claimed["task"]["status"], "in_progress")
        self.assertEqual(claimed["task"]["lease"]["seconds"], 60)
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "claim", "taskId": task["id"]})

    def test_directive_targets_one_agent_or_everyone(self):
        wf.handle(self.bus, {"action": "push_directive", "message": "Pause edits",
                             "agentId": "Builder", "pin": True})
        history = self.bus.chat_history(limit=10)
        entry = history["messages"][-1]
        self.assertEqual(entry["text"], "Pause edits")
        self.assertEqual(entry["role"], "operator")
        self.assertTrue(entry["pinned"])
        self.assertEqual(entry["meta"]["to"], self.builder["id"])
        wf.handle(self.bus, {"action": "push_directive", "message": "Stand by"})
        self.assertEqual(self.bus.chat_history(limit=10)["messages"][-1]["meta"]["to"], "all")

    def test_bad_inputs_are_value_errors(self):
        for payload in ({"action": "push_task"},
                        {"action": "push_directive"},
                        {"action": "assign", "taskId": "x"},
                        {"action": "claim"},
                        {"action": "review"},
                        {"action": "explode"}):
            with self.assertRaises(ValueError):
                wf.handle(self.bus, payload)


class TestScorecardAndBrief(WorkflowBusFixture):
    def test_scorecard_counts_the_work(self):
        done = self.push(title="Done work", agentId="Builder")["task"]
        self.bus.claim_task(done["id"], self.builder["id"])
        self.bus.complete_task(done["id"], self.builder["id"], result="ok")
        bounced = self.push(title="Bounced", agentId="QA")["task"]
        self.bus.claim_task(bounced["id"], self.qa["id"])
        self.bus.complete_task(bounced["id"], self.qa["id"], result="v1")
        self.bus.review_task(bounced["id"], "operator", "changes_requested", "redo")
        wf.handle(self.bus, {"action": "pull_result", "taskId": done["id"]})

        card = wf.scorecard(self.bus)
        rows = {row["name"]: row for row in card["agents"]}
        self.assertEqual(rows["Builder"]["completed"], 1)
        self.assertEqual(rows["Builder"]["claimed"], 1)
        self.assertEqual(rows["Builder"]["pulled"], 1)
        self.assertIsNotNone(rows["Builder"]["avgCycleMinutes"])
        self.assertEqual(rows["QA"]["changesRequested"], 1)
        self.assertEqual(card["totals"]["completed"], 1)
        self.assertEqual(card["totals"]["changesRequested"], 1)

    def test_brief_markdown_escapes_cells_and_lists_lanes(self):
        task = self.push(title="Build | the <HUD>", agentId="Builder", priority="high")["task"]
        self.bus.claim_task(task["id"], self.builder["id"])
        brief = wf.handle(self.bus, {"action": "brief", "title": "Standup"})
        md = brief["markdown"]
        self.assertIn("# Standup", md)
        self.assertIn("## In flight (1)", md)
        self.assertIn("Build \\| the &lt;HUD&gt;", md)
        self.assertIn("| Builder | builder | online |", md)
        self.assertEqual(brief["format"], "markdown")
        self.assertNotIn("<HUD>", md)

    def test_brief_html_is_self_contained_and_escaped(self):
        self.push(title="<script>alert(1)</script>", agentId="QA")
        html = wf.handle(self.bus, {"action": "brief", "format": "html"})["markdown"]
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)
        text = wf.handle(self.bus, {"action": "brief", "format": "text"})["markdown"]
        self.assertIn("# Workflow brief", text)
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "brief", "format": "pdf"})

    def test_brief_write_is_confined_to_reports(self):
        self.push(title="One")
        written = wf.handle(self.bus, {"action": "brief", "write": True,
                                       "path": "../../../etc/passwd.md"})
        path = Path(written["path"])
        self.addCleanup(lambda: shutil.rmtree(HERE / "bridge_state" / "reports", ignore_errors=True))
        self.assertEqual(path.parent, (HERE / "bridge_state" / "reports").resolve())
        self.assertEqual(path.name, "passwd.md")
        self.assertTrue(path.exists())
        self.assertIn("# Workflow brief", path.read_text(encoding="utf-8"))

    def test_read_only_matrix(self):
        self.assertTrue(wf.is_read_only({"action": "board"}))
        self.assertTrue(wf.is_read_only({}))
        self.assertTrue(wf.is_read_only({"action": "scorecard"}))
        self.assertTrue(wf.is_read_only({"action": "brief"}))
        self.assertFalse(wf.is_read_only({"action": "brief", "write": True}))
        for action in ("push_task", "push_directive", "pull_result", "claim", "assign", "review"):
            self.assertFalse(wf.is_read_only({"action": action}), action)


class TestWorkflowHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="arena-wf-http-")
        cls.port = _free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.admin = "admin-secret-workflow"
        cls.httpd, cls.state = create_http_server(host="127.0.0.1", port=cls.port,
                                                  token=cls.admin, state_dir=cls.tmp)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.state._reaper_stop.set()
        cls.state.tunnel.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, path, method="GET", body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}

    def test_get_board_and_scope_split(self):
        reader = self.state.tokens.create("wf-reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("wf-writer", role="write", rate_limit=100, burst=100)["token"]

        status, board = self.req("/api/workflow", token=reader)
        self.assertEqual(status, 200)
        self.assertEqual(board["schema"], "arena-workflow/1")
        self.assertIn("nodes", board)

        status, _ = self.req("/api/workflow", token=writer)
        self.assertEqual(status, 200)

        status, _ = self.req("/api/workflow?limit=1&lane=queued", token=reader)
        self.assertEqual(status, 200)
        for index in range(3):
            self.state.bus.create_task("Page task " + str(index))
        status, page = self.req("/api/workflow?limit=1&offset=1&query=Page%20task", token=reader)
        self.assertEqual(status, 200)
        self.assertEqual(page["pagination"]["offset"], 1)
        self.assertEqual(page["pagination"]["returned"], 1)
        self.assertEqual(page["pagination"]["filteredTotal"], 3)
        self.assertTrue(page["pagination"]["truncated"])
        self.assertEqual(page["pagination"]["nextOffset"], 2)

        # A read token cannot push; the same body is accepted with write.
        push = {"action": "push_task", "title": "HTTP task", "agentId": "Builder"}
        self.assertEqual(self.req("/api/workflow", "POST", push, reader)[0], 403)
        status, created = self.req("/api/workflow", "POST", push, writer)
        self.assertEqual(status, 200, created)
        task_id = created["task"]["id"]

        self.assertEqual(self.req("/api/workflow?bad", "GET", None, reader)[0], 200)
        # A read-only board POST is allowed with read scope.
        status, board = self.req("/api/workflow", "POST", {"action": "board"}, reader)
        self.assertEqual(status, 200)
        self.assertTrue(any(n.get("taskId") == task_id for n in board["nodes"]))

        # Errors map to 400/404 instead of a 500.
        self.assertEqual(self.req("/api/workflow", "POST", {"action": "nope"}, writer)[0], 400)
        self.assertEqual(self.req("/api/workflow", "POST",
                                  {"action": "pull_result", "taskId": "task-nope"}, writer)[0], 404)
        self.assertEqual(self.req("/api/workflow", "POST",
                                  {"action": "pull_result", "taskId": task_id}, writer)[0], 400)

    def test_template_discovery_and_search_http_scope(self):
        reader = self.state.tokens.create("wf-template-reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("wf-template-writer", role="write", rate_limit=100, burst=100)["token"]
        status, templates = self.req("/api/workflow", "POST", {"action": "templates"}, reader)
        self.assertEqual(status, 200)
        self.assertIn("audit", templates["templates"])
        status, created = self.req("/api/workflow", "POST", {"action": "push_task", "title": "API audit needle",
                                  "template": "audit", "acceptanceCriteria": ["inspect evidence"]}, writer)
        self.assertEqual(status, 200)
        self.assertEqual(created["task"]["acceptanceCriteria"], ["inspect evidence"])
        status, board = self.req("/api/workflow?query=needle&limit=1", token=reader)
        self.assertEqual(status, 200)
        tasks = [node for node in board["nodes"] if node["kind"] == "task"]
        self.assertEqual([task["title"] for task in tasks], ["API audit needle"])
        self.assertEqual(board["pagination"]["filteredTotal"], 1)

    def test_work_package_http_permissions(self):
        reader = self.state.tokens.create("wf-package-reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("wf-package-writer", role="write", rate_limit=100, burst=100)["token"]
        task = self.state.bus.create_task("Package over REST", detail="portable brief")
        status, exported = self.req("/api/workflow", "POST", {"action": "package_export", "taskId": task["id"]}, reader)
        self.assertEqual(status, 200)
        package = exported["package"]
        self.assertEqual(self.req("/api/workflow", "POST", {"action": "package_import", "package": package}, reader)[0], 403)
        status, preview = self.req("/api/workflow", "POST", {"action": "package_import", "package": package}, writer)
        self.assertEqual(status, 200)
        self.assertTrue(preview["dryRun"])
        status, created = self.req("/api/workflow", "POST", {"action": "package_import", "package": package, "dryRun": False}, writer)
        self.assertEqual(status, 200)
        self.assertEqual(created["task"]["title"], "Package over REST")

    def test_chat_http_read_only_scope_poll_mutation_and_unknown_target(self):
        reader = self.state.tokens.create("chat-reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("chat-writer", role="write", rate_limit=100, burst=100)["token"]
        agent = self.state.bus.register_agent("ChatBot", role="qa")
        # Unknown toAgent maps to 404 instead of an unhandled 500.
        status, _ = self.req("/api/chat", "POST",
                             {"action": "send", "role": "operator", "text": "hi", "toAgent": "agent-missing"}, writer)
        self.assertEqual(status, 404)
        # Valid targeted directive starts as sent.
        status, sent = self.req("/api/chat", "POST",
                                {"action": "send", "role": "operator", "text": "check logs", "toAgent": agent["id"]}, writer)
        self.assertEqual(status, 200)
        self.assertEqual(sent["message"]["deliveryState"], "sent")
        # Default poll mutates deliveredToAgent, so read token is refused (403).
        self.assertEqual(self.req("/api/chat", "POST", {"action": "poll", "agentId": agent["id"]}, reader)[0], 403)
        # Peek poll (markDelivered=False) is allowed with read scope and leaves deliveryState=sent.
        status, peek = self.req("/api/chat", "POST",
                                {"action": "poll", "agentId": agent["id"], "markDelivered": False}, reader)
        self.assertEqual(status, 200)
        self.assertEqual(peek["unreadCount"], 1)
        self.assertEqual(self.state.bus.chat_history()["messages"][-1]["deliveryState"], "sent")
        # Read-only Inspector blocks POST /api/chat writes (403) while allowing history and peek poll.
        self.state.read_only = True
        try:
            self.assertEqual(self.req("/api/chat", "POST",
                                      {"action": "send", "role": "operator", "text": "blocked"}, writer)[0], 403)
            self.assertEqual(self.req("/api/chat", "POST", {"action": "poll", "agentId": agent["id"]}, writer)[0], 403)
            self.assertEqual(self.req("/api/chat", "POST",
                                      {"action": "poll", "agentId": agent["id"], "markDelivered": False}, writer)[0], 200)
            self.assertEqual(self.req("/api/chat", "POST", {"action": "history"}, writer)[0], 200)
        finally:
            self.state.read_only = False

    def test_full_pull_review_over_http(self):
        writer = self.state.tokens.create("wf-loop", role="write", rate_limit=100, burst=100)["token"]
        agent = self.state.bus.register_agent("HTTP Builder", "builder")
        status, created = self.req("/api/workflow", "POST",
                                   {"action": "push_task", "title": "Loop", "agentId": agent["id"],
                                    "directive": "go"}, writer)
        self.assertEqual(status, 200)
        task_id = created["task"]["id"]
        self.state.bus.claim_task(task_id, agent["id"])
        self.state.bus.complete_task(task_id, agent["id"], result="finished", artifacts=["a.txt"])

        status, pulled = self.req("/api/workflow", "POST",
                                  {"action": "pull_result", "taskId": task_id}, writer)
        self.assertEqual(status, 200)
        self.assertEqual(pulled["result"], "finished")
        status, reviewed = self.req("/api/workflow", "POST",
                                    {"action": "review", "taskId": task_id,
                                     "decision": "changes_requested", "note": "again"}, writer)
        self.assertEqual(status, 200)
        self.assertEqual(reviewed["task"]["status"], "todo")

        status, brief = self.req("/api/workflow", "POST", {"action": "brief"}, writer)
        self.assertEqual(status, 200)
        self.assertIn("## Agents", brief["markdown"])

    def test_read_only_inspector_allows_the_board_but_not_pushes(self):
        tmp = tempfile.mkdtemp(prefix="arena-wf-ro-")
        ro = BridgeState(read_only=True, state_dir=tmp)
        ro.bus.register_agent("RO Agent", "builder")
        try:
            board = ro.workflow_snapshot()
            self.assertEqual(board["schema"], "arena-workflow/1")
            self.assertEqual(len([n for n in board["nodes"] if n["kind"] == "agent"]), 1)
            # The model has no read-only switch of its own: the HTTP gate is the
            # enforcement point, so exercise it over a real socket.
            port = _free_port()
            httpd, state = create_http_server(host="127.0.0.1", port=port, token="", read_only=True,
                                              state_dir=tempfile.mkdtemp(prefix="arena-wf-ro2-"))
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(base + "/api/workflow", timeout=20) as resp:
                    self.assertEqual(resp.status, 200)
                body = json.dumps({"action": "push_task", "title": "nope"}).encode("utf-8")
                request = urllib.request.Request(base + "/api/workflow", data=body, method="POST",
                                                 headers={"Content-Type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(request, timeout=20)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                state._reaper_stop.set()
                state.tunnel.stop()
                httpd.shutdown()
                httpd.server_close()
                shutil.rmtree(state.state_dir, ignore_errors=True)
        finally:
            ro._reaper_stop.set()
            ro.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)


class TestMcpWiring(unittest.TestCase):
    def test_tools_are_listed_and_classified_per_action(self):
        names = {spec["name"] for spec in TOOL_SPECS}
        self.assertIn("workflow_board", names)
        self.assertIn("workflow_brief", names)
        board_spec = next(s for s in TOOL_SPECS if s["name"] == "workflow_board")
        self.assertIn("pull_result", board_spec["inputSchema"]["properties"]["action"]["enum"])
        brief_spec = next(s for s in TOOL_SPECS if s["name"] == "workflow_brief")
        self.assertIn("markdown", brief_spec["inputSchema"]["properties"]["format"]["enum"])

        self.assertTrue(is_tool_call_read_only("workflow_board", {"action": "board"}))
        self.assertTrue(is_tool_call_read_only("workflow_board", {"action": "scorecard"}))
        self.assertTrue(is_tool_call_read_only("workflow_board", {"action": "package_export", "taskId": "x"}))
        self.assertFalse(is_tool_call_read_only("workflow_board", {"action": "package_import", "package": {}}))
        self.assertFalse(is_tool_call_read_only("workflow_board", {"action": "push_task"}))
        self.assertTrue(is_tool_call_read_only("workflow_brief", {}))
        self.assertFalse(is_tool_call_read_only("workflow_brief", {"write": True}))

    def test_dispatch_round_trip_through_direct_client(self):
        tmp = tempfile.mkdtemp(prefix="arena-wf-mcp-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        state = BridgeState(state_dir=tmp)
        client = BridgeClient(direct_dispatch=state.direct_dispatch)
        agent = state.bus.register_agent("MCP Builder", "builder")

        board = execute_tool(client, "workflow_board", {"action": "board"})
        self.assertEqual(board["schema"], "arena-workflow/1")
        pushed = execute_tool(client, "workflow_board",
                              {"action": "push_task", "title": "MCP task",
                               "agentId": agent["id"]})
        self.assertEqual(pushed["action"], "push_task")
        adopted = execute_tool(client, "workflow_board", {
            "action": "facility_adopt", "taskId": pushed["task"]["id"],
            "risk": "TETH", "workType": "insight", "form": "ink-gull", "day": 2,
        })
        self.assertIn("facility-abnormality", adopted["task"]["tags"])
        breached = execute_tool(client, "workflow_board", {
            "action": "facility_breach", "taskId": pushed["task"]["id"],
            "reason": "MCP round-trip containment incident",
        })
        self.assertEqual(breached["task"]["status"], "blocked")
        issued = execute_tool(client, "workflow_board", {
            "action": "facility_suppression_order", "taskId": pushed["task"]["id"],
            "agentId": agent["id"], "reason": "Stabilize and document verified containment.", "day": 2,
        })
        order = issued["task"]
        for subtask in list(order["subtasks"]):
            state.bus.claim_task(order["id"], agent["id"], subtask_id=subtask["id"])
            state.bus.complete_subtask(order["id"], subtask["id"], agent["id"], "Verified by MCP test fixture")
        state.bus.complete_task(order["id"], agent["id"], result="Containment verified with evidence.")
        execute_tool(client, "workflow_board", {
            "action": "review", "taskId": order["id"], "decision": "approved",
        })
        sealed = execute_tool(client, "workflow_board", {
            "action": "facility_seal", "taskId": pushed["task"]["id"],
            "suppressionTaskId": order["id"],
        })
        self.assertEqual(sealed["task"]["status"], "done")
        self.assertIn("facility-contained", sealed["task"]["tags"])
        execute_tool(client, "workflow_board", {
            "action": "review", "taskId": pushed["task"]["id"], "decision": "approved",
        })
        brief = execute_tool(client, "workflow_brief", {"format": "markdown"})
        self.assertIn("# Workflow brief", brief["markdown"])
        scores = execute_tool(client, "workflow_board", {"action": "scorecard"})
        self.assertIn("agents", scores)


class TestTargetedOperatorDirectives(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-chat-route-")
        self.bus = AgentBus(Path(self.tmp) / "bus.json")
        self.a = self.bus.register_agent("Agent A", "builder")
        self.b = self.bus.register_agent("Agent B", "qa")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_targeted_message_is_only_delivered_and_acknowledged_by_recipient(self):
        msg = self.bus.chat_send("Operator", "Review dependency X", role="operator", to_agent=self.a["id"])
        other = self.bus.chat_pop_unread_for_agent(agent_id=self.b["id"])
        self.assertEqual(other["unreadCount"], 0)
        delivered = self.bus.chat_pop_unread_for_agent(agent_id=self.a["id"])
        self.assertEqual([m["id"] for m in delivered["unreadMessages"]], [msg["id"]])
        wrong_ack = self.bus.chat_ack([msg["id"]], agent_id=self.b["id"])
        self.assertEqual(wrong_ack["acknowledged"], 0)
        right_ack = self.bus.chat_ack([msg["id"]], agent_id=self.a["id"])
        self.assertEqual(right_ack["acknowledged"], 1)
        self.assertEqual(self.bus.chat_history()["messages"][-1]["deliveryState"], "acknowledged")

    def test_public_intent_requires_registered_agent_and_is_explicitly_authored(self):
        with self.assertRaisesRegex(ValueError, "registered agentId"):
            self.bus.handle({"action": "public_intent", "text": "hello"})
        with self.assertRaises(KeyError):
            self.bus.handle({"action": "public_intent", "agentId": "not-registered", "text": "hello"})
        result = self.bus.handle({"action": "public_intent", "agentId": self.a["id"], "text": "I am checking the task criteria."})
        self.assertEqual(result["role"], "agent")
        self.assertEqual(result["agentId"], self.a["id"])
        self.assertEqual(result["meta"], {"kind": "public_intent", "authored": True})
        self.assertEqual(result["deliveryState"], "delivered")
        self.assertFalse(result["repliedByAgent"])

    def test_targeted_delivery_survives_reload_and_legacy_broadcast_remains(self):
        msg = self.bus.chat_send("Operator", "Private route", role="operator", to_agent=self.a["id"])
        restarted = AgentBus(Path(self.tmp) / "bus.json")
        self.assertEqual(restarted.chat_pop_unread_for_agent(agent_id=self.b["id"])["unreadCount"], 0)
        self.assertEqual(restarted.chat_pop_unread_for_agent(agent_id=self.a["id"])["unreadMessages"][0]["id"], msg["id"])
        broadcast = restarted.chat_send("Operator", "Legacy broadcast", role="operator")
        self.assertTrue(any(m["id"] == broadcast["id"] for m in restarted.chat_pop_unread_for_agent(agent_id=self.b["id"])["unreadMessages"]))

class TestWorkPackages(WorkflowBusFixture):
    def test_export_import_dry_run_limits_redaction_and_no_execution(self):
        dependency = self.bus.create_task("Prerequisite")
        source = self.bus.create_task("Package task", detail="Read docs token=SECRET123", depends_on=[dependency["id"]],
                                      acceptance_criteria=["verify locally"])
        self.bus.complete_task(source["id"], self.builder["id"], result="Bearer PRIVATESECRET", artifacts=["docs/result.md"])
        exported = wf.handle(self.bus, {"action": "package_export", "taskId": source["id"]})
        package = exported["package"]
        self.assertEqual(package["schema"], "arena-work-package/1")
        encoded = json.dumps(package)
        self.assertNotIn("SECRET123", encoded)
        self.assertNotIn("PRIVATESECRET", encoded)
        before = len(self.bus.tasks)
        preview = wf.handle(self.bus, {"action": "package_import", "package": package})
        self.assertTrue(preview["dryRun"])
        self.assertEqual(len(self.bus.tasks), before)
        self.assertFalse(preview["preview"]["instructionsExecuted"])
        imported = wf.handle(self.bus, {"action": "package_import", "package": package, "dryRun": False})
        self.assertEqual(len(self.bus.tasks), before + 1)
        self.assertFalse(imported["instructionsExecuted"])
        self.assertFalse(imported["dependenciesLinked"])
        self.assertIn("Imported dependency reference", imported["task"]["detail"])

    def test_rejects_wrong_schema_oversize_and_malformed_criteria(self):
        with self.assertRaisesRegex(ValueError, "schema"):
            wf.handle(self.bus, {"action": "package_import", "package": {"schema": "old"}})
        package = {"schema": "arena-work-package/1", "task": {"title": "valid", "acceptanceCriteria": ["x"] * 31}}
        with self.assertRaisesRegex(ValueError, "acceptanceCriteria"):
            wf.handle(self.bus, {"action": "package_import", "package": package})
        package = {"schema": "arena-work-package/1", "task": {"title": "x"}, "extra": "z" * (128 * 1024)}
        with self.assertRaisesRegex(ValueError, "128 KiB"):
            wf.handle(self.bus, {"action": "package_import", "package": package})

class TestTaskTemplates(WorkflowBusFixture):
    def test_template_action_and_task_defaults(self):
        templates = wf.handle(self.bus, {"action": "templates"})["templates"]
        self.assertIn("playtest", templates)
        self.assertTrue(wf.is_read_only({"action": "templates"}))
        created = self.push(title="Verify session", template="playtest")["task"]
        self.assertEqual(created["template"], "playtest")
        self.assertEqual(created["priority"], "high")
        self.assertGreaterEqual(len(created["acceptanceCriteria"]), 3)
        custom = self.push(title="Custom checks", template="audit", acceptanceCriteria=["custom"])['task']
        self.assertEqual(custom["acceptanceCriteria"], ["custom"])
        with self.assertRaisesRegex(ValueError, "unknown task template"):
            self.push(title="Invalid", template="made-up")

class TestTaskOrchestrationValidation(WorkflowBusFixture):
    def test_criteria_and_dependency_validation_prevent_cycles(self):
        first = self.bus.create_task("First", acceptance_criteria=["works", "passes test"])
        second = self.bus.create_task("Second", depends_on=[first["id"]])
        self.assertEqual(first["acceptanceCriteria"], ["works", "passes test"])
        with self.assertRaisesRegex(ValueError, "unknown dependencies"):
            self.bus.create_task("Missing", depends_on=["task-absent"])
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.bus.update_task(first["id"], dependsOn=[second["id"]])
        with self.assertRaisesRegex(ValueError, "itself"):
            self.bus.update_task(first["id"], dependsOn=[first["id"]])
        updated = self.bus.update_task(second["id"], acceptanceCriteria=["review result"])
        self.assertEqual(updated["acceptanceCriteria"], ["review result"])

class TestReliabilityBoundaries(WorkflowBusFixture):
    def test_lane_filter_applies_before_cap_and_reports_truncation(self):
        for i in range(3):
            self.push(title=f"Queued {i}")
        done = self.push(title="Finished")['task']
        self.bus.complete_task(done['id'], self.builder['id'], result='ok')
        self.bus.review_task(done['id'], decision='approved')
        board = wf.build_board(self.bus, lane='done', limit=1)
        self.assertEqual(board['pagination'], {'limit': 1, 'offset': 0, 'returned': 1, 'filteredTotal': 1,
                                               'truncated': False, 'nextOffset': None})
        self.assertEqual(board['countsScope'], 'returned_page')
        board = wf.build_board(self.bus, lane='queued', limit=2)
        self.assertEqual(board['pagination']['filteredTotal'], 3)
        self.assertTrue(board['pagination']['truncated'])

    def test_release_requires_owner_and_expired_lease_cannot_renew_or_complete(self):
        task = self.push(title='Lease protected')['task']
        claimed = self.bus.claim_task(task['id'], self.builder['id'], lease_seconds=30)
        self.assertEqual(claimed['lease']['seconds'], 30)
        with self.assertRaises(ValueError):
            self.bus.release_task(task['id'], self.qa['id'])
        self.bus.tasks[task['id']]['lease']['expiresAt'] = 1
        with self.assertRaises(ValueError):
            self.bus.renew_task(task['id'], self.builder['id'])
        with self.assertRaises(ValueError):
            self.bus.complete_task(task['id'], self.builder['id'], 'stale')
        self.assertEqual(self.bus.tasks[task['id']]['status'], 'todo')

    def test_bounded_search_filters_before_pagination(self):
        self.push(title="Inspect door", detail="Find Alpha", tags=["audit"])
        self.push(title="Inspect window", detail="Find Beta", tags=["audit"])
        board = wf.build_board(self.bus, query="ALPHA", limit=1)
        self.assertEqual(board["pagination"]["filteredTotal"], 1)
        self.assertEqual([n["title"] for n in board["nodes"] if n["kind"] == "task"], ["Inspect door"])
        board = wf.build_board(self.bus, query="audit", limit=1)
        self.assertEqual(board["pagination"]["filteredTotal"], 2)
        self.assertTrue(board["pagination"]["truncated"])
        next_page = wf.build_board(self.bus, query="audit", limit=1, offset=1)
        self.assertEqual(next_page["pagination"]["offset"], 1)
        self.assertEqual(next_page["pagination"]["returned"], 1)
        self.assertFalse(next_page["pagination"]["truncated"])
        self.assertIsNone(next_page["pagination"]["nextOffset"])

    def test_claim_lease_duration_is_bounded(self):
        task = self.push(title='Bounded lease')['task']
        claimed = self.bus.claim_task(task['id'], self.builder['id'], lease_seconds=999999)
        self.assertEqual(claimed['lease']['seconds'], 3600)

    def test_lease_expires_at_exact_boundary_and_requeues_for_another_agent(self):
        task = self.push(title='Boundary lease')['task']
        self.bus.claim_task(task['id'], self.builder['id'], lease_seconds=30)
        self.bus.tasks[task['id']]['lease']['expiresAt'] = wf._now()
        reclaimed = self.bus.claim_task(task['id'], self.qa['id'], lease_seconds=15)
        self.assertEqual(reclaimed['assignee'], self.qa['id'])
        self.assertEqual(reclaimed['leaseExpiries'], 1)
        expired = [event for event in self.bus.feed(since=0, limit=100)['events']
                   if event.get('kind') == 'task.lease_expired']
        self.assertEqual(len(expired), 1)


class TestFacilityBackendHardening(WorkflowBusFixture):
    def test_raw_chat_send_cannot_spoof_public_intent_metadata(self):
        spoofed = self.bus.handle({
            "action": "chat_send",
            "sender": "Ghost",
            "role": "agent",
            "text": "Forged update",
            "meta": {"kind": "public_intent", "authored": True, "note": "keep"},
        })
        self.assertNotEqual(spoofed["meta"].get("kind"), "public_intent")
        self.assertNotIn("authored", spoofed["meta"])
        self.assertEqual(spoofed["meta"].get("note"), "keep")

    def test_public_intent_supports_optional_task_link_validation(self):
        task = self.bus.create_task("Linked chamber")
        linked = self.bus.handle({
            "action": "public_intent",
            "agentId": self.builder["id"],
            "taskId": task["id"],
            "text": "Starting containment check",
        })
        self.assertEqual(linked["meta"], {"kind": "public_intent", "authored": True, "taskId": task["id"]})
        with self.assertRaises(KeyError):
            self.bus.handle({
                "action": "public_intent",
                "agentId": self.builder["id"],
                "taskId": "task-missing",
                "text": "Should fail",
            })

    def test_collaborator_presence_edges_case_sensitive_id_and_subtask_workflow(self):
        mixed = self.bus.register_agent("MixedCase", role="reviewer", agent_id="agent-AbC999")
        pushed = wf.handle(self.bus, {
            "action": "push_task",
            "title": "Abnormality Alpha",
            "detail": "Inspect every seal",
            "subtasks": ["Seal A", "Seal B"],
        })
        task = pushed["task"]
        sub_ids = [s["id"] for s in task["subtasks"]]
        self.assertEqual(len(sub_ids), 2)
        wf.handle(self.bus, {"action": "claim", "taskId": task["id"], "agentId": self.builder["id"], "subtaskId": sub_ids[0]})
        wf.handle(self.bus, {"action": "claim", "taskId": task["id"], "agentId": mixed["id"], "subtaskId": sub_ids[1]})

        board = wf.build_board(self.bus, query="Seal B")
        self.assertEqual(board["pagination"]["filteredTotal"], 1)
        tnode = next(n for n in board["nodes"] if n.get("taskId") == task["id"])
        self.assertIn("MixedCase", tnode["assigneeNames"])
        self.assertEqual(tnode["subtasks"][1]["assigneeName"], "MixedCase")
        self.assertEqual(tnode["subtaskProgress"], {"total": 2, "done": 0, "active": 2, "todo": 0})
        self.assertEqual(tnode["detailPreview"], "Inspect every seal")
        mnode = next(n for n in board["nodes"] if n.get("agentId") == mixed["id"])
        self.assertTrue(mnode["busy"])
        self.assertEqual(mnode["openTasks"], 1)
        self.assertIn(task["id"], mnode["currentTaskIds"])
        self.assertTrue(any(e["id"] == f"collaborating:{task['id']}:{mixed['id']}" for e in board["edges"]))

        # Completing a subtask via workflow_board enforces lease ownership.
        with self.assertRaises(ValueError):
            wf.handle(self.bus, {"action": "complete_subtask", "taskId": task["id"],
                                 "subtaskId": sub_ids[1], "agentId": self.builder["id"]})
        done_res = wf.handle(self.bus, {"action": "complete_subtask", "taskId": task["id"],
                                        "subtaskId": sub_ids[1], "agentId": mixed["id"], "result": "verified"})
        self.assertEqual(done_res["task"]["subtasks"][1]["status"], "done")
        brief_md = wf.render_brief(wf.build_board(self.bus), wf.scorecard(self.bus))
        self.assertIn("1/2 subtasks", brief_md)

    def test_sweep_stale_releases_offline_collaborator_subtask_without_dropping_online_owner(self):
        task = self.bus.create_task("Joint probe", subtasks=["Primary leg", "Side leg"])
        self.bus.claim_task(task["id"], self.builder["id"], lease_seconds=3600)
        self.bus.claim_task(task["id"], self.qa["id"], lease_seconds=3600)
        now = wf._now()
        self.bus.agents[self.builder["id"]]["lastSeen"] = now - 5
        self.bus.agents[self.qa["id"]]["lastSeen"] = now - 1000
        swept = self.bus.sweep_stale(offline_seconds=900, now=now)
        self.assertEqual(swept["tasksReaped"], 0)
        self.assertEqual(swept["subtasksReaped"], 1)
        live = self.bus.tasks[task["id"]]
        self.assertEqual(live["status"], "in_progress")
        self.assertEqual(live["assignee"], self.builder["id"])
        self.assertEqual(live["subtasks"][0]["status"], "in_progress")
        self.assertEqual(live["subtasks"][1]["status"], "todo")
        self.assertIsNone(live["subtasks"][1]["assignee"])
        self.assertNotIn(self.qa["id"], live["participants"])
        self.assertNotIn(self.qa["id"], live["assignees"])

    def test_mcp_schemas_expose_public_intent_and_subtask_workflow_actions(self):
        from mcp_core import TOOL_MAP, is_tool_call_read_only
        bus_props = TOOL_MAP["agent_bus"]["inputSchema"]["properties"]
        self.assertIn("public_intent", bus_props["action"]["enum"])
        self.assertIn("text", bus_props)
        self.assertFalse(is_tool_call_read_only("agent_bus", {"action": "public_intent", "agentId": "a", "text": "x"}))
        wf_props = TOOL_MAP["workflow_board"]["inputSchema"]["properties"]
        self.assertIn("complete_subtask", wf_props["action"]["enum"])
        self.assertIn("subtasks", wf_props)
        self.assertIn("subtaskId", wf_props)
        for action in ("facility_adopt", "facility_breach", "facility_suppression_order", "facility_seal"):
            self.assertIn(action, wf_props["action"]["enum"])
            self.assertFalse(is_tool_call_read_only("workflow_board", {"action": action}))
        for field in ("risk", "workType", "form", "day", "reason", "suppressionTaskId"):
            self.assertIn(field, wf_props)
        self.assertFalse(is_tool_call_read_only("workflow_board", {"action": "complete_subtask"}))

    def test_persistence_mode_0600_expiry_durability_and_subtask_reap_counter(self):
        path = Path(self.tmp) / "bus.json"
        task = self.bus.create_task("Durable expiry", subtasks=["Leg 1", "Leg 2"])
        self.bus.claim_task(task["id"], self.builder["id"], lease_seconds=30)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(Path(self.tmp).glob("*.tmp")), [])
        # Expire both primary and subtask leases and trigger via a failing renew; disk must persist expiry immediately.
        self.bus.tasks[task["id"]]["lease"]["expiresAt"] = 1
        self.bus.tasks[task["id"]]["participants"][self.builder["id"]]["lease"]["expiresAt"] = 1
        with self.assertRaises(ValueError):
            self.bus.renew_task(task["id"], self.builder["id"])
        reloaded = AgentBus(path)
        self.assertEqual(reloaded.tasks[task["id"]]["status"], "todo")
        expired_events = [e for e in reloaded.feed(since=0, limit=100)["events"] if e.get("kind") == "task.lease_expired"]
        sub_expired = [e for e in reloaded.feed(since=0, limit=100)["events"] if e.get("kind") == "task.subtask_lease_expired"]
        self.assertEqual(len(expired_events), 1)
        self.assertEqual(len(sub_expired), 1)
        # Collaborator visible in list_tasks(assignee=...) and subtasksReaped persists.
        reloaded.claim_task(task["id"], self.builder["id"], lease_seconds=3600)
        reloaded.claim_task(task["id"], self.qa["id"], lease_seconds=3600)
        qa_tasks = reloaded.list_tasks(assignee=self.qa["id"])["tasks"]
        self.assertTrue(any(t["id"] == task["id"] for t in qa_tasks))
        now = wf._now()
        reloaded.agents[self.builder["id"]]["lastSeen"] = now - 5
        reloaded.agents[self.qa["id"]]["lastSeen"] = now - 1000
        reloaded.sweep_stale(offline_seconds=900, now=now)
        reloaded_again = AgentBus(path)
        self.assertEqual(reloaded_again.subtasks_reaped, 1)

    def test_high_volume_concurrent_lease_contention_and_board_scaling(self):
        import threading
        import time

        agents = [self.bus.register_agent(f"Worker-{i}", role="builder") for i in range(8)]
        # 8 threads racing for 1 exclusive task: strictly 1 winner.
        solo = self.bus.create_task("Contended solo")
        barrier = threading.Barrier(len(agents))
        winners = []
        win_lock = threading.Lock()

        def try_solo(aid):
            barrier.wait()
            try:
                self.bus.claim_task(solo["id"], aid, lease_seconds=60)
                with win_lock:
                    winners.append(aid)
            except ValueError:
                pass

        threads = [threading.Thread(target=try_solo, args=(a["id"],)) for a in agents]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.bus.tasks[solo["id"]]["assignee"], winners[0])

        # 8 threads racing for 4 distinct subtasks: strictly 4 distinct active owners.
        major = self.bus.create_task("Contended major", subtasks=[f"Part {i}" for i in range(4)])
        barrier2 = threading.Barrier(len(agents))
        sub_winners = []

        def try_sub(aid):
            barrier2.wait()
            try:
                self.bus.claim_task(major["id"], aid, lease_seconds=60)
                with win_lock:
                    sub_winners.append(aid)
            except ValueError:
                pass

        threads2 = [threading.Thread(target=try_sub, args=(a["id"],)) for a in agents]
        for th in threads2:
            th.start()
        for th in threads2:
            th.join()
        self.assertEqual(len(sub_winners), 4)
        self.assertEqual(len(set(sub_winners)), 4)
        assigned_subs = [s["assignee"] for s in self.bus.tasks[major["id"]]["subtasks"]]
        self.assertEqual(len(set(assigned_subs)), 4)
        self.assertNotIn(None, assigned_subs)

        # 200-task board build, search & pagination stays fast and bounded.
        mem_bus = AgentBus(persist=False)
        for i in range(6):
            mem_bus.register_agent(f"Scale-{i}", role="builder")
        for i in range(200):
            mem_bus.create_task(
                f"Chamber {i:03d}",
                detail="needle-alpha" if i % 10 == 0 else "routine",
                subtasks=[f"step-{i}-a", f"step-{i}-b"] if i % 5 == 0 else None,
            )
        t0 = time.perf_counter()
        page = wf.build_board(mem_bus, query="needle-alpha", limit=5, offset=5)
        elapsed = time.perf_counter() - t0
        self.assertEqual(page["pagination"]["filteredTotal"], 20)
        self.assertEqual(page["pagination"]["returned"], 5)
        self.assertEqual(page["pagination"]["nextOffset"], 10)
        self.assertLess(elapsed, 2.0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
