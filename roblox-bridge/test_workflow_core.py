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
        self.assertEqual(board["version"], "6.5.0")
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
        brief = execute_tool(client, "workflow_brief", {"format": "markdown"})
        self.assertIn("# Workflow brief", brief["markdown"])
        scores = execute_tool(client, "workflow_board", {"action": "scorecard"})
        self.assertIn("agents", scores)


if __name__ == "__main__":
    unittest.main(verbosity=2)
