#!/usr/bin/env python3
"""
test_bridge_mcp.py — Comprehensive automated test suite for the v6.1.0
Arena <-> Roblox Studio Bridge, CLI, and MCP Server (stdio + Streamable HTTP).

Tests:
  1. Exact 32-bit FNV-1a test vectors & UTF-8 round-trip fidelity
  2. Local Luau toolchain pre-flight (`luau_check`): syntax errors, undefined globals, clean files
  3. Token recovery in `setup.py` (verifying HTTP 401 token mismatch trap is cured) & `.mcp.json` writer
  4. Streamable HTTP MCP (`POST /mcp`, `GET /mcp`, `DELETE /mcp`, notifications `202`, batches, auth)
  5. MCP `stdio` subprocess transport (BOTH newline-delimited JSON and LSP `Content-Length` framing,
     auto-attach to running bridge AND standalone embedded bridge mode)
  6. All MCP tools end-to-end against stateful `MockWorld` v4.1.0:
     - Session/State (`get_studio_state`, `list_studios`, `ping_studio`)
     - Exploration (`survey_place`, `inspect_instance`, `search_game_tree`, `get_properties`, `compare_instances`)
     - Scripts (`script_read` with line ranges, `read_scripts_batch`, `write_script` with luau_check + expectedHash,
       `multi_edit` exact & line-splice & ambiguity guard, `script_search`, `script_grep`,
       `find_and_replace_scripts` dryRun + live + auto-snapshot, `open_script_in_editor`, `require_fresh`)
     - Execution & Playtest (`execute_luau` Edit/Server/Client, `start_stop_play`, `run_playtest_scenario`, `get_console_output`)
     - Instances (`build_tree`, `set_properties`, `mass_set_properties`, `clone_instance` grid offset,
       `reparent_or_rename`, `delete_instance`)
     - Attributes & Tags (`manage_attributes`, `manage_tags`)
     - World (`manage_selection`, `manage_camera`, `undo_redo` real tree rollback!, `edit_terrain`,
       `insert_asset` script-stripping protection)
     - Drift, Package Sync & Snapshots (`drift_and_sync` push/check/pull on a real Luau package folder, `manage_snapshots` restore)
  7. Read-Only Inspector mode server-side enforcement (both MCP tools/call AND REST `/api/jobs`)
  8. CLI (`arena_studio.py`) end-to-end execution including UTF-8 non-ASCII characters (`—`, `·`)
"""

import copy
import hashlib
import json
import os
import re
import socket
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from bus_core import AgentBus

HERE = Path(__file__).resolve().parent
TOOL_TEST_METRICS = {}

def record_tool_metric(name: str, elapsed: float, passed: bool = True):
    metric = TOOL_TEST_METRICS.setdefault(name, {"status": "pass", "calls": 0, "durationSec": 0.0})
    metric["calls"] += 1
    metric["durationSec"] = round(metric["durationSec"] + elapsed, 4)
    if not passed:
        metric["status"] = "fail"

sys.path.insert(0, str(HERE))

from mcp_core import (  # noqa: E402
    KIT_INTEGRITY_FALLBACK, PEER_FALLBACK, POLICY_FALLBACK, PROMPTS, RESOURCES,
    RESOURCE_TEMPLATES, BridgeClient, MCPDispatcher, TOOL_SPECS, UnsafePathError,
    apply_skill_helper, audit_kit_integrity_report, execute_tool, fnv1a_32,
    fnv1a_hex, get_mcp_prompt, read_mcp_resource, run_luau_check,
    search_skills_helper, skill_references_helper,
)
from mock_studio import run_mock_loop  # noqa: E402
from scene_auditor import audit_3d_hierarchy  # noqa: E402
from ui_linter import audit_tree_on_viewport, run_multi_viewport_audit  # noqa: E402
from viewport_renderer import _blit_scaled_rgba, render_scene_png  # noqa: E402
from image_pipeline import decode_png_rgba  # noqa: E402
from rbxmx_pipeline import parse_rbxmx_to_tree, serialize_tree_to_rbxmx  # noqa: E402
from server import BridgeState, create_http_server  # noqa: E402
import server as bridge_server  # noqa: E402
import setup as bridge_setup  # noqa: E402


# ---------------------------------------------------------------------------
# Dashboard sources (v6.1.0, P4-D1)
# ---------------------------------------------------------------------------
# `dashboard_html()` used to inline ~3,000 lines of HTML/CSS/JS, so a test could
# assert on the whole page in one string. The dashboard now lives in
# `roblox-bridge/static/` and the served page only references it, so assertions
# about behaviour read the three files and assertions about the served document
# read `dashboard_html()`.

DASHBOARD_SOURCES = ("index.html", "dashboard.css", "dashboard.js")


def dashboard_source(name: str) -> str:
    """One static dashboard file, with the version placeholder substituted."""
    return (bridge_server.STATIC_DIR / name).read_text(encoding="utf-8").replace(
        "__BRIDGE_VERSION__", bridge_server.VERSION
    )


def dashboard_bundle() -> str:
    """All three static sources concatenated, for whole-page assertions."""
    return "\n".join(dashboard_source(n) for n in DASHBOARD_SOURCES)


class _MockTunnelHealthResponse:
    def __init__(self, version="8.6.5", ok=True, status=200, final_url=None):
        self.status = status
        self.final_url = final_url
        self._body = json.dumps({"ok": ok, "version": version}).encode("utf-8")

    def read(self):
        return self._body

    def geturl(self):
        return self.final_url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _mock_tunnel_health_response(version="8.6.5", ok=True, status=200, final_url=None):
    return _MockTunnelHealthResponse(version=version, ok=ok, status=status, final_url=final_url)


class TestSkillDiscovery(unittest.TestCase):
    def test_offline_search_pagination_and_application(self):
        from mcp_core import search_skills_helper, apply_skill_helper, read_mcp_resource
        first = search_skills_helper("", 0, 2)
        second = search_skills_helper("", first["nextCursor"], 2)
        self.assertTrue(set(x["name"] for x in first["results"]).isdisjoint(x["name"] for x in second["results"]))
        self.assertEqual(search_skills_helper("xyzzyunmatchedterm")["total"], 0)
        self.assertIn("Standalone .rbxlx", next(x for x in search_skills_helper(limit=100)["results"] if x["name"] == "roblox-rbxlx-and-opencloud")["description"])
        for name, query in (("roblox-cross-platform-accessibility", "accessibility"),
                            ("roblox-multiplayer-interactions", "multiplayer"),
                            ("roblox-data-reliability", "persistence")):
            self.assertIn(name, [item["name"] for item in search_skills_helper(query, limit=100)["results"]])
            self.assertIn("## Verification", apply_skill_helper(name)["instructions"])

        skill = apply_skill_helper("roblox-stud-ui-design")
        self.assertEqual(skill["instructions"], read_mcp_resource(None, skill["uri"])["contents"][0]["text"])
        for name in ("../AGENTS.md", "/tmp", "missing", ""):
            with self.assertRaises((KeyError, ValueError)):
                apply_skill_helper(name)
        for args in (("", -1, 1), ("", 0, 0), ("", 0, 101)):
            with self.assertRaises(ValueError):
                search_skills_helper(*args)

    def test_task_search_relevance_and_stability(self):
        from mcp_core import search_skills_helper, is_tool_call_read_only
        self.assertTrue(is_tool_call_read_only("search_skills", {}))
        self.assertEqual(execute_tool(None, "search_skills", {"query": "how do I"})["total"], 0)
        self.assertEqual(search_skills_helper("how do I fix xyzzyunmatchedterm")["total"], 0)
        for query, expected in (("how do I handle a failed datastore load", "roblox-data-reliability"),
                                ("receipts and duplicate purchase rewards", "roblox-monetization"),
                                ("show me adaptive music", "audio-design"),
                                ("ROBLOX-STUD-UI-DESIGN", "roblox-stud-ui-design")):
            results = search_skills_helper(query, limit=100)["results"]
            self.assertEqual(results[0]["name"], expected, query)
            self.assertTrue(results[0]["matchedFields"])
            self.assertNotIn("how", results[0]["matchedTerms"])
            self.assertEqual(results, search_skills_helper(query, limit=100)["results"])
        complete = search_skills_helper("gamepad menu", limit=100)["results"]
        page1 = search_skills_helper("gamepad menu", limit=1)
        page2 = search_skills_helper("gamepad menu", cursor=page1["nextCursor"], limit=1)
        self.assertEqual(page1["results"] + page2["results"], complete[:2])
        self.assertEqual(search_skills_helper("gamepad menu", cursor=100)["results"], [])
        self.assertGreater(search_skills_helper("  ")["total"], 0)
        self.assertEqual(search_skills_helper("!!!")["total"], 0)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, description in (("alpha", "Roblox common uncommon"), ("beta", "Roblox common"), ("gamma", "Roblox common")):
                directory = root / name
                directory.mkdir()
                (directory / "SKILL.md").write_text(f"---\ndescription: {description}\n---\n", encoding="utf-8")
            with mock.patch("mcp_core._find_skills_dir", return_value=root):
                results = search_skills_helper("common uncommon", limit=100)["results"]
                self.assertEqual([item["name"] for item in results], ["alpha", "beta", "gamma"])
                self.assertGreater(results[0]["score"], results[1]["score"])
                self.assertEqual(results[1]["score"], results[2]["score"])


    def test_search_reference_only_and_limits(self):
        from mcp_core import search_skills_helper, is_tool_call_read_only
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("alpha", "beta"):
                skill = root / name
                (skill / "references").mkdir(parents=True)
                (skill / "SKILL.md").write_text("---\ndescription: example\n---\nGeneral advice", encoding="utf-8")
                (skill / "references" / "guide.md").write_text("Uniquephrase use carefully", encoding="utf-8")
            (root / "alpha" / "references" / "oversized.md").write_bytes(b"x" * (256 * 1024 + 1))
            (root / "alpha" / "references" / "invalid.md").write_bytes(b"\xff\xfe")
            (root / "secret.md").write_text("secretphrase", encoding="utf-8")
            try:
                (root / "alpha" / "references" / "link.md").symlink_to(root / "secret.md")
            except (OSError, NotImplementedError):
                pass
            with mock.patch("mcp_core._find_skills_dir", return_value=root):
                self.assertEqual(search_skills_helper("uniquephrase")["total"], 0)
                result = execute_tool(None, "search_skills", {"query": "UNIQUEPHRASE", "includeReferences": True, "limit": 1})
                self.assertTrue(is_tool_call_read_only("search_skills", {"includeReferences": True}))
                self.assertEqual(result["total"], 2)
                self.assertEqual(result["results"][0]["name"], "alpha")
                self.assertEqual(result["results"][0]["matchedFields"], ["references"])
                self.assertEqual(result["results"][0]["matchedReferences"], [{"path": "references/guide.md", "matchedTerms": ["uniquephrase"]}])
                self.assertEqual(result["referenceSearch"]["filesSkipped"], 2)
                self.assertFalse(result["referenceSearch"]["complete"])
                page = search_skills_helper("uniquephrase", cursor=result["nextCursor"], limit=1, include_references=True)
                self.assertEqual(page["results"][0]["name"], "beta")
                self.assertEqual(search_skills_helper("secretphrase", include_references=True)["total"], 0)
                self.assertFalse(search_skills_helper("", include_references=True)["referenceSearch"]["complete"])
                with mock.patch("mcp_core.SKILL_SEARCH_MAX_REFERENCE_FILES", 1):
                    capped = search_skills_helper("uniquephrase", include_references=True)
                    self.assertFalse(capped["referenceSearch"]["complete"])
                    self.assertEqual(capped["referenceSearch"]["filesScanned"], 1)
                with mock.patch("mcp_core.SKILL_SEARCH_MAX_REFERENCE_BYTES", 1):
                    capped = search_skills_helper("uniquephrase", include_references=True)
                    self.assertEqual(capped["total"], 0)
                    self.assertFalse(capped["referenceSearch"]["complete"])
                with self.assertRaises(ValueError):
                    search_skills_helper("x", include_references="true")

    def test_reference_listing_read_and_boundaries(self):
        from mcp_core import skill_references_helper, is_tool_call_read_only, SKILL_REFERENCE_MAX_BYTES
        self.assertTrue(is_tool_call_read_only("skill_references", {"action": "read"}))
        self.assertGreater(execute_tool(None, "skill_references", {"name": "roblox-lessons"})["total"], 0)
        first = skill_references_helper("roblox-lessons", limit=2)
        second = skill_references_helper("roblox-lessons", cursor=first["nextCursor"], limit=2)
        self.assertEqual(len(first["items"]), 2)
        self.assertNotEqual(first["items"][0]["path"], second["items"][0]["path"])
        data = skill_references_helper("roblox-lessons", "read", "references/ui.md")
        self.assertIn("TextScaled", data["content"])
        lines = data["content"].splitlines(keepends=True)
        excerpt = skill_references_helper("roblox-lessons", "read", "references/ui.md", start_line=2, end_line=4)
        self.assertEqual(excerpt["content"], "".join(lines[1:4]))
        self.assertEqual(excerpt["lineRange"], {"start": 2, "end": 4, "total": len(lines)})
        empty = skill_references_helper("roblox-lessons", "read", "references/ui.md", start_line=len(lines) + 1)
        self.assertEqual(empty["content"], "")
        self.assertIsNone(empty["lineRange"]["end"])
        for kwargs in ({"start_line": 0}, {"start_line": True}, {"start_line": 4, "end_line": 3}):
            with self.assertRaises(ValueError):
                skill_references_helper("roblox-lessons", "read", "references/ui.md", **kwargs)
        with self.assertRaises(ValueError):
            skill_references_helper("roblox-lessons", start_line=1)

        self.assertEqual(skill_references_helper("roblox-data-reliability")["total"], 0)
        for path in ("../SKILL.md", "/etc/passwd", "references/../SKILL.md", "references/missing.md", "references\\ui.md"):
            with self.assertRaises(KeyError):
                skill_references_helper("roblox-lessons", "read", path)
        with self.assertRaises(KeyError):
            skill_references_helper("../roblox-lessons")
        with self.assertRaises(ValueError):
            skill_references_helper("roblox-lessons", cursor=-1)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "sample"
            refs = skill / "references"
            refs.mkdir(parents=True)
            (skill / "SKILL.md").write_text("# Sample", encoding="utf-8")
            (refs / "large.md").write_bytes(b"x" * (SKILL_REFERENCE_MAX_BYTES + 1))
            (refs / "binary.png").write_bytes(b"not markdown")
            (root / "secret.md").write_text("secret", encoding="utf-8")
            try:
                (refs / "link.md").symlink_to(root / "secret.md")
                (refs / "linked-dir").symlink_to(root, target_is_directory=True)
            except (OSError, NotImplementedError):
                pass
            with mock.patch("mcp_core._find_skills_dir", return_value=root):
                result = skill_references_helper("sample")
                self.assertEqual([x["path"] for x in result["items"]], ["references/large.md"])
                self.assertFalse(result["items"][0]["readable"])
                with self.assertRaises(ValueError):
                    skill_references_helper("sample", "read", "references/large.md")
                with self.assertRaises(KeyError):
                    skill_references_helper("sample", "read", "references/link.md")


class TestToolDiscovery(unittest.TestCase):
    def test_search_catalog_offline_and_read_only_filtering(self):
        from mcp_core import search_tools_helper, is_tool_call_read_only
        self.assertTrue(is_tool_call_read_only("search_tools", {}))
        self.assertEqual(execute_tool(None, "search_tools", {"query": "performance"})["results"][0]["name"], "perf_audit")
        self.assertEqual(search_tools_helper("WRITE_SCRIPT")["results"][0]["name"], "write_script")
        self.assertEqual(search_tools_helper("how do I")["total"], 0)
        full = search_tools_helper(limit=100)
        first = search_tools_helper(limit=3)
        second = search_tools_helper(cursor=first["nextCursor"], limit=3)
        self.assertEqual(first["results"] + second["results"], full["results"][:6])
        self.assertEqual(search_tools_helper(cursor=999)["results"], [])
        strict = search_tools_helper(read_only_only=True, limit=100)
        self.assertTrue(all(x["annotations"]["readOnlyHint"] for x in strict["results"]))
        self.assertNotIn("manage_attributes", [x["name"] for x in strict["results"]])
        inspector = execute_tool(BridgeClient(read_only=True), "search_tools", {"limit": 100})
        names = {x["name"] for x in inspector["results"]}
        self.assertNotIn("write_script", names)
        self.assertIn("manage_attributes", names)
        self.assertFalse(next(x for x in inspector["results"] if x["name"] == "manage_attributes")["annotations"]["readOnlyHint"])
        self.assertIn("manage_plugin_handoff", names)
        self.assertFalse(next(x for x in inspector["results"] if x["name"] == "manage_plugin_handoff")["annotations"]["readOnlyHint"])
        for kwargs in ({"cursor": -1}, {"limit": 0}, {"limit": 101}, {"read_only_only": "true"}):
            with self.assertRaises(ValueError):
                search_tools_helper(**kwargs)

    def test_onboarding_skill_and_reference_discovery_offline(self):
        from mcp_core import search_skills_helper, apply_skill_helper, skill_references_helper
        name = "roblox-onboarding-progression"
        names = [x["name"] for x in search_skills_helper("first session onboarding progression", limit=100)["results"]]
        self.assertIn(name, names)
        text = apply_skill_helper(name)["instructions"]
        for term in ("server", "rejoin", "permission", "physical devices", "production DataStores"):
            self.assertIn(term, text)
        listing = skill_references_helper(name)
        self.assertIn("references/milestone-matrix.md", [entry["path"] for entry in listing["items"]])
        content = skill_references_helper(name, "read", "references/milestone-matrix.md")
        self.assertIn("Server completion evidence", content["content"])
        self.assertIn("offline/mock", content["content"])
        client = BridgeClient(read_only=True)
        result = execute_tool(client, "apply_skill", {"name": name})
        self.assertIn("does not change", result["instructions"])

    def test_streaming_skill_discovery_and_reference_without_peer(self):
        from mcp_core import search_skills_helper, apply_skill_helper, skill_references_helper
        name = "roblox-world-streaming"
        self.assertIn(name, [x["name"] for x in search_skills_helper("world streaming replication", limit=100)["results"]])
        instructions = apply_skill_helper(name)["instructions"]
        for phrase in ("RequestStreamAroundAsync", "server", "unbounded", "physical devices", "permission"):
            self.assertIn(phrase, instructions)
        listing = skill_references_helper(name)
        path = "references/streaming-test-matrix.md"
        self.assertIn(path, [item["path"] for item in listing["items"]])
        reference_search = search_skills_helper("resource-constrained", limit=100, include_references=True)
        match = next(item for item in reference_search["results"] if item["name"] == name)
        self.assertTrue(reference_search["referenceSearch"]["complete"])
        self.assertTrue(any(item["path"] == path for item in match["matchedReferences"]))
        text = skill_references_helper(name, "read", path)["content"]
        self.assertIn("Two clients", text)
        self.assertIn("not evidence", text)
        client = BridgeClient(read_only=True)
        with mock.patch.object(client, "submit_job") as jobs:
            self.assertIn("streamed-out", execute_tool(client, "apply_skill", {"name": name})["instructions"])
            jobs.assert_not_called()

    def test_performance_skill_discovery(self):
        from mcp_core import search_skills_helper, apply_skill_helper
        names = [x["name"] for x in search_skills_helper("performance profiling", limit=100)["results"]]
        self.assertIn("roblox-performance-profiling", names)
        skill = apply_skill_helper("roblox-performance-profiling")
        self.assertIn("perf_audit", skill["instructions"])
        self.assertIn("physical", skill["instructions"])


class TestMultiEditValidation(unittest.TestCase):
    def test_invalid_edits_rejected_before_gate_task_or_job(self):
        from mcp_core import MCPDispatcher
        from confirm_gate import ConfirmGate
        client = BridgeClient()
        dispatcher = MCPDispatcher(client, gate=ConfirmGate(mode="write"))
        invalid = [[], ["bad"], [{}], [{"oldText": "a", "newText": 3}],
                   [{"oldText": "a", "newText": "b", "replaceAll": "false"}],
                   [{"oldText": "a", "startLine": 1, "endLine": 2, "newText": "b"}],
                   [{"startLine": 2, "newText": "b"}],
                   [{"startLine": True, "endLine": 1, "newText": "b"}],
                   [{"startLine": 3, "endLine": 1, "newText": "b"}],
                   [{"startLine": 1, "endLine": 1, "newText": "b", "replaceAll": True}]]
        with mock.patch.object(client, "submit_job") as submit:
            for edits in invalid:
                for task in (False, True):
                    params = {"name": "multi_edit", "arguments": {"path": "game.X", "edits": edits, "createIfMissing": True}}
                    if task:
                        params["task"] = {}
                    result = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                    self.assertEqual(result["error"]["code"], -32602, edits)
            submit.assert_not_called()
        self.assertEqual(dispatcher.gate.status()["pendingCount"], 0)
        self.assertEqual(dispatcher.tasks, {})

    def test_valid_text_and_line_insertion_shapes(self):
        from mcp_core import validate_action_arguments
        for edits in ([{"oldText": "", "newText": "prefix"}],
                      [{"oldText": "a", "newText": "b", "replaceAll": True}],
                      [{"startLine": 1, "endLine": 0, "newText": "insert"}],
                      [{"startLine": 3, "endLine": 4, "newText": "replace"}]):
            self.assertEqual(validate_action_arguments("multi_edit", {"edits": edits}), "")

    def test_plan_only_reads_builds_diff_hash_and_never_writes(self):
        from mcp_core import is_tool_call_read_only
        client = BridgeClient()
        source = chr(10).join(["local value = 1", "print(value)", ""])
        live_hash = fnv1a_hex(source)
        args = {"path": "ServerScriptService.Game", "edits": [{"oldText": "value = 1", "newText": "value = 2"}],
                "expectedHash": live_hash, "planOnly": True}
        with (mock.patch.object(client, "submit_job", return_value={"status": "done", "result": {"source": source}}) as job,
              mock.patch("mcp_core.check_luau_source", return_value={"ok": True, "syntaxOk": True, "backend": "fixture", "compileErrors": [], "warnings": []})):
            plan = execute_tool(client, "multi_edit", args)
        job.assert_called_once_with("read_script", {"path": args["path"]}, wait=30.0, dm="auto", peer_id=None)
        self.assertTrue(plan["planOnly"])
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["beforeHash"], live_hash)
        self.assertNotEqual(plan["beforeHash"], plan["afterHash"])
        self.assertIn("local value = 2", plan["diff"])
        self.assertEqual(plan["syntaxStatus"], "pass")
        self.assertEqual(plan["applyArguments"]["expectedHash"], live_hash)
        self.assertTrue(is_tool_call_read_only("multi_edit", args))

    def test_read_only_inspector_allows_plan_but_blocks_the_apply(self):
        from mcp_core import MCPDispatcher
        client = BridgeClient(read_only=True)
        dispatcher = MCPDispatcher(client)
        base_args = {"path": "game.Script", "edits": [{"oldText": "a", "newText": "b"}]}
        with mock.patch("mcp_core.execute_tool", return_value={"ok": True, "planOnly": True, "applied": False}) as execute:
            plan = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                              "params": {"name": "multi_edit", "arguments": dict(base_args, planOnly=True)}})
            self.assertFalse(plan["result"]["isError"])
            denied = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                "params": {"name": "multi_edit", "arguments": base_args}})
            self.assertTrue(denied["result"]["isError"])
            self.assertEqual(execute.call_count, 1)

    def test_plan_only_refuses_stale_hash_and_ambiguous_edits(self):
        client = BridgeClient()
        source = chr(10).join(["x", "x", ""])
        with mock.patch.object(client, "submit_job", return_value={"status": "done", "result": {"source": source}}) as job:
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                execute_tool(client, "multi_edit", {"path": "game.Script", "edits": [{"oldText": "x", "newText": "y"}],
                                                         "expectedHash": "wrong", "planOnly": True})
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                execute_tool(client, "multi_edit", {"path": "game.Script", "edits": [{"oldText": "x", "newText": "y"}], "planOnly": True})
        self.assertEqual(job.call_count, 2)


class TestBatchWriteValidation(unittest.TestCase):
    def test_invalid_later_entry_never_starts_validation_task_or_job(self):
        from mcp_core import MCPDispatcher
        from confirm_gate import ConfirmGate
        client = BridgeClient()
        dispatcher = MCPDispatcher(client, gate=ConfirmGate(mode="write"))
        good = {"parent": "ServerStorage", "name": "A", "source": "return 1"}
        invalid = [None, {}, {**good, "source": None}, {**good, "name": "  "},
                   {**good, "className": "Folder"}, {**good, "expectedHash": 10},
                   {**good, "replaceInstance": "false"}, {**good, "properties": []},
                   {**good, "attributes": False}, {**good, "tags": ["tag", 1]}]
        with mock.patch.object(client, "submit_job") as submit, mock.patch("mcp_core._check_with_fallback") as check:
            for bad in invalid:
                for task in (False, True):
                    params = {"name": "batch_write", "arguments": {"files": [good, bad]}}
                    if task:
                        params["task"] = {}
                    response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                    self.assertEqual(response["error"]["code"], -32602, bad)
            submit.assert_not_called()
            check.assert_not_called()
        self.assertEqual(dispatcher.gate.status()["pendingCount"], 0)
        self.assertEqual(dispatcher.tasks, {})

    def test_supported_entries_and_empty_batch(self):
        from mcp_core import validate_action_arguments
        self.assertTrue(validate_action_arguments("batch_write", {"files": []}))
        entry = {"parent": "ServerStorage", "name": "A", "source": "", "className": "ModuleScript", "expectedHash": "", "replaceInstance": False, "attributes": {}, "properties": {}, "tags": ["tag"]}
        self.assertEqual(validate_action_arguments("batch_write", {"files": [entry]}), "")


class TestInstanceActionValidation(unittest.TestCase):
    def test_invalid_operations_rejected_before_gate_task_or_job(self):
        from mcp_core import MCPDispatcher
        from confirm_gate import ConfirmGate
        client = BridgeClient()
        dispatcher = MCPDispatcher(client, gate=ConfirmGate(mode="write"))
        invalid = [("delete_instance", {"paths": []}),
                   ("delete_instance", {"paths": ["Workspace.Part", None]}),
                   ("delete_instance", {"paths": ["./"]}),
                   ("mass_set_properties", {"paths": ["Workspace.Part"]}),
                   ("mass_set_properties", {"paths": ["Workspace.Part", 42], "properties": {"Name": "A"}}),
                   ("set_properties", {"path": "", "properties": {"Name": "A"}}),
                   ("set_properties", {"path": "Workspace.Part", "properties": {}}),
                   ("reparent_or_rename", {"paths": ["Workspace.Part"]}),
                   ("reparent_or_rename", {"paths": ["Workspace.A", "Workspace.B"], "newName": "X"}),
                   ("clone_instance", {"path": "Workspace.Part", "count": 501}),
                   ("clone_instance", {"path": "Workspace.Part", "offset": [0, True, 1]}),
                   ("clone_instance", {"path": "Workspace.Part", "offset": [0, 1]}),
                   ("clone_instance", {"path": "Workspace.Part", "offset": [0, float("inf"), 1]}),
                   ("clone_instance", {"path": "Workspace.Part", "offset": [0, 10**400, 1]})]
        with mock.patch.object(client, "submit_job") as submit:
            for name, args in invalid:
                for task in (False, True):
                    params = {"name": name, "arguments": args}
                    if task:
                        params["task"] = {}
                    response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                    self.assertEqual(response["error"]["code"], -32602, (name, args))
            submit.assert_not_called()
        self.assertEqual(dispatcher.gate.status()["pendingCount"], 0)
        self.assertEqual(dispatcher.tasks, {})

    def test_supported_action_shapes(self):
        from mcp_core import validate_action_arguments
        valid = [("delete_instance", {"paths": ["Workspace.Part", "ServerStorage/Missing"]}),
                 ("mass_set_properties", {"paths": ["Workspace.Part"], "relative": {"Position": [0, 1, 0]}}),
                 ("set_properties", {"path": "Workspace.Part", "properties": {"Anchored": False}}),
                 ("reparent_or_rename", {"paths": ["Workspace.A", "Workspace.B"], "newParent": "Workspace.Folder"}),
                 ("reparent_or_rename", {"paths": ["Workspace.A"], "newName": "B"}),
                 ("clone_instance", {"path": "Workspace.Part", "count": 500, "offset": [0, 1.5, -2]})]
        for name, args in valid:
            self.assertEqual(validate_action_arguments(name, args), "", (name, args))


class TestInspectChildTruncation(unittest.TestCase):
    def test_exact_child_cap_is_complete_and_overflow_is_bounded(self):
        from mock_studio import MockWorld

        world = MockWorld()
        exact = world.execute({"type": "inspect", "payload": {
            "path": "Workspace", "depth": 1, "maxChildren": 2,
        }})
        self.assertEqual(exact["childCount"], 2)
        self.assertEqual(len(exact["children"]), 2)
        self.assertNotIn("childrenTruncated", exact)

        truncated = world.execute({"type": "inspect", "payload": {
            "path": "Workspace", "depth": 1, "maxChildren": 1,
        }})
        self.assertEqual(truncated["childCount"], 2)
        self.assertEqual(len(truncated["children"]), 1)
        self.assertTrue(truncated["childrenTruncated"])

        # Direct REST jobs cannot force unbounded recursion or child expansion.
        bounded = world.execute({"type": "inspect", "payload": {
            "path": "Workspace", "depth": 10000, "maxChildren": 10000,
        }})
        self.assertEqual(len(bounded["children"]), 2)
        self.assertNotIn("childrenTruncated", bounded)
        plugin = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        self.assertIn("if #allChildren > childCap then", plugin)
        self.assertIn("local childCap = math.floor(math.clamp(requestedChildCap, 1, 500))", plugin)
        self.assertIn("local inspectDepth = math.floor(math.clamp(requestedDepth, 0, 10))", plugin)


class TestCameraSafety(unittest.TestCase):
    def test_default_read_dispatches_explicit_get_through_inspector(self):
        from mcp_core import MCPDispatcher
        with tempfile.TemporaryDirectory() as temp:
            state = BridgeState(read_only=True, state_dir=temp)
            self.addCleanup(state._reaper_stop.set)
            self.addCleanup(state.tunnel.stop)
            client = BridgeClient(read_only=True)
            dispatcher = MCPDispatcher(client)
            def submit(kind, payload, **kwargs):
                state.enqueue_job(kind, payload)
                return {"status": "done", "result": {"fov": 70}}
            with mock.patch.object(client, "submit_job", side_effect=submit) as submit_job:
                for args in ({}, {"action": "get"}):
                    response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "manage_camera", "arguments": args}})
                    self.assertFalse(response["result"]["isError"])
                    self.assertEqual(submit_job.call_args.args[1]["action"], "get")
                response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "manage_camera", "arguments": {"action": "set", "fov": 80}}})
                self.assertTrue(response["result"]["isError"])
                self.assertEqual(submit_job.call_count, 2)
            with self.assertRaises(PermissionError):
                state.enqueue_job("camera", {"action": "set", "fov": 80})

    def test_invalid_camera_set_rejected_before_partial_mutation(self):
        from mcp_core import MCPDispatcher, validate_action_arguments
        client = BridgeClient()
        dispatcher = MCPDispatcher(client)
        invalid = [{"action": "focus"}, {"action": "focus", "path": "Workspace.Part", "distanceMultiplier": -1},
                   {"action": "set"}, {"action": "set", "lookAt": [0, 1, 2]},
                   {"action": "set", "fov": 70, "position": [1, 2]},
                   {"action": "set", "position": [1, True, 3]},
                   {"action": "set", "position": [1, float("nan"), 3]},
                   {"action": "set", "fov": 121}]
        with mock.patch.object(client, "submit_job") as submit:
            for args in invalid:
                for task in (False, True):
                    params = {"name": "manage_camera", "arguments": args}
                    if task:
                        params["task"] = {}
                    response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                    self.assertEqual(response["error"]["code"], -32602, args)
            submit.assert_not_called()
        self.assertEqual(dispatcher.tasks, {})
        for args in ({}, {"action": "focus", "path": "Workspace.Part"},
                     {"action": "set", "position": [0, 1, 2], "lookAt": [0, 0, 0], "fov": 70},
                     {"action": "set", "fov": 1}):
            self.assertEqual(validate_action_arguments("manage_camera", args), "")


class TestActionSafety(unittest.TestCase):
    def test_mixed_action_classifications(self):
        from mcp_core import is_tool_call_read_only, TOOL_MAP, MCPDispatcher
        writable = [("agent_bus", {"action": "post"}),
                    ("agent_bus", {"action": "status", "agentId": "a", "status": "idle"}),
                    ("agent_bus", {"action": "export", "path": "out.md"}),
                    ("self_test", {}), ("require_fresh", {"path": "game.X"}),
                    ("open_script_in_editor", {"path": "game.X"}),
                    ("audit_ui_layout", {"deviceSweep": True}),
                    ("capture_viewport", {"saveFile": "x.png"}),
                    ("render_offline", {"saveFile": "x.png"}),
                    ("screenshot_gui", {"saveFile": "x.png"})]
        reads = [("agent_bus", {"action": "stats"}), ("agent_bus", {"action": "status"}),
                 ("agent_bus", {"action": "export"}), ("self_test", {"includeStudioSmoke": False}),
                 ("open_script_in_editor", {"listOnly": True}), ("audit_ui_layout", {}),
                 ("capture_viewport", {}), ("render_offline", {}), ("screenshot_gui", {})]
        for name, args in writable:
            self.assertFalse(is_tool_call_read_only(name, args), (name, args))
            self.assertFalse(TOOL_MAP[name]["annotations"]["readOnlyHint"], name)
        for name, args in reads:
            self.assertTrue(is_tool_call_read_only(name, args), (name, args))
        client = BridgeClient(read_only=True)
        dispatcher = MCPDispatcher(client)
        for name, args in writable:
            result = dispatcher._invoke_tool(name, args)
            self.assertTrue(result["isError"], (name, args))
        self.assertTrue(dispatcher._invoke_tool("bridge_ops", {"action": "confirm_approve", "requestId": "x"})["isError"])
        advertised = {x["name"]: x for x in dispatcher.visible_tools()}
        self.assertFalse(advertised["agent_bus"]["annotations"]["readOnlyHint"])
        self.assertNotIn("require_fresh", advertised)

    def test_rest_read_only_rejects_fresh_require(self):
        state = BridgeState(read_only=True, state_dir=tempfile.mkdtemp(prefix="arena-ro-require-"))
        try:
            with self.assertRaises(PermissionError):
                state.enqueue_job("require_fresh", {"path": "game.X"})
        finally:
            state._reaper_stop.set()
            state.tunnel.stop()


class TestServerJobLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-server-jobs-")
        self.state = BridgeState(state_dir=self.tmp)

    def tearDown(self):
        self.state._reaper_stop.set()
        self.state.tunnel.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_busy_server_peer_stays_online_and_is_not_evicted(self):
        peer = self.state.record_poll({"peer": ["server-long"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
        job, _ = self.state.enqueue_job("run_luau", {"code": "task.wait(10)"}, dm="server", timeout=30)
        with self.state.lock:
            stale_at = time.time() - (bridge_server.PEER_ONLINE_WINDOW + 3)
            self.state.jobs[job["id"]].update({"status": "running", "claimedBy": peer["peerId"], "claimed": stale_at})
            self.state.peers[peer["peerId"]]["lastPoll"] = stale_at
        with self.state.lock:
            rows = self.state._active_peers_unlocked()
        row = next(p for p in rows if p["peerId"] == peer["peerId"])
        self.assertTrue(row["online"])
        self.assertTrue(row["busy"])
        self.assertEqual(row["currentJobId"], job["id"])
        outcome = self.state.evict_playtest_peers("playtest_job_completed")
        self.assertEqual(outcome["evictedPeers"], 0)
        with self.state.lock:
            row = next(p for p in self.state._active_peers_unlocked() if p["peerId"] == peer["peerId"])
        self.assertTrue(row["online"])

    def test_job_error_and_wait_timeout_surface_diagnostics(self):
        import mcp_core
        with self.assertRaisesRegex(RuntimeError, "probe_timeout.*auditSeq=41.*claimedBy=server-worker"):
            mcp_core._unwrap_job({"id": "job-1", "status": "error", "error": "probe_timeout: timed out",
                                 "auditSeq": 41, "claimedBy": "server-worker"})
        with self.assertRaisesRegex(RuntimeError, "claimed and running on peer=server-worker"):
            mcp_core._unwrap_job({"id": "job-2", "status": "running", "claimedBy": "server-worker", "attempts": 1})

    def test_probe_error_response_waits_for_audit_sequence(self):
        peer = self.state.record_poll({"peer": ["server-error"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
        job, done = self.state.enqueue_job("run_luau", {"code": "task.wait(40)"}, dm="server", timeout=45)
        claimed = self.state.poll_for_job(peer, wait_seconds=0.01)
        self.assertEqual(claimed["id"], job["id"])
        self.assertTrue(self.state.complete_job({"id": job["id"], "ok": False,
                                                "error": "probe_timeout: timed out waiting for runtime result",
                                                "peerId": peer["peerId"], "dm": "server"}))
        self.assertTrue(done.is_set())
        final = self.state.direct_dispatch("get_job", {"id": job["id"]})
        self.assertEqual(final["error"].split(":", 1)[0], "probe_timeout")
        self.assertIsInstance(final.get("auditSeq"), int)

    def test_self_test_single_flight_shares_one_run_across_concurrent_callers(self):
        """Regression: concurrent self-test calls each spawned a full suite.

        The suite runs for minutes; an operator re-clicking after a browser
        timeout (or a retrying agent) used to launch a second full run in
        parallel, doubling CPU load and racing the first for state. Concurrent
        callers must share the in-flight run; a call after completion runs fresh.
        """
        import mcp_core

        calls = []
        release = threading.Event()

        def fake_impl(client, include_studio_smoke=True, timeout=600):
            calls.append(1)
            release.wait(timeout=10)
            return {"ok": True, "marker": len(calls)}

        results = []
        errors = []

        def call():
            try:
                results.append(mcp_core.run_bridge_self_test(None, include_studio_smoke=False, timeout=30))
            except Exception as exc:  # noqa: BLE001 - asserted empty below
                errors.append(exc)

        with mock.patch.object(mcp_core, "_run_bridge_self_test_impl", side_effect=fake_impl):
            threads = [threading.Thread(target=call) for _ in range(3)]
            for t in threads:
                t.start()
            # Give the other two threads time to pile onto the guard, then let
            # the single shared run finish.
            deadline = time.monotonic() + 10
            while not calls and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)
            release.set()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            self.assertEqual(len(calls), 1, "concurrent self-test calls must share one run")
            self.assertEqual(len(results), 3)
            self.assertTrue(all(r is results[0] for r in results))
            again = mcp_core.run_bridge_self_test(None, include_studio_smoke=False, timeout=30)
            self.assertEqual(len(calls), 2)
            self.assertEqual(again["marker"], 2)


class TestServerDmJobHardening(unittest.TestCase):
    """Offline, deterministic coverage for the V7 server-DM hardening (PR #8).

    PR #8 changed the MCP/server behaviour but left the *MCP-side* paths
    untested. These tests pin:

      * the `peer_busy` vs `no_peer`/`no_client_peer` distinction in
        BridgeClient.submit_job (the "misleading queued timeout" fix),
      * the execute_luau / submit_job timeout math: the plugin's bounded
        `_timeout` probe, the +5s MCP dispatch margin, and the capped
        (30..120s) job-watchdog margin,
      * the reaper / playtest-eviction guarantees that keep a long (>=10s)
        server job alive while its synchronous peer cannot heartbeat,
      * 5-run repeatability of a 10s server probe and job<->audit correlation.

    NOTE: nothing here drives a live Roblox Studio peer or the real tunnel.
    The 10-second runtime wait is *simulated* at the job/peer-state layer;
    the live Studio/tunnel acceptance items from the handoff remain outstanding.
    """

    # -- MCP-side: peer_busy vs no_peer surface (the "misleading queued timeout") --

    def _fake_dispatch_client(self, peer_rows, sink):
        def dispatch(action, payload):
            if action == "peers":
                return {"peers": peer_rows}
            if action == "submit_job":
                sink["body"] = payload
                sink["count"] = sink.get("count", 0) + 1
                return {"status": "done", "id": "job-x", "result": {"returned": "{}"}}
            return {}
        return BridgeClient(direct_dispatch=dispatch)

    def test_submit_job_says_peer_busy_not_no_peer_for_busy_server_peer(self):
        sink = {}
        client = self._fake_dispatch_client(
            [{"peerId": "p1", "dm": "server", "online": True, "busy": True, "ageSeconds": 8.0}],
            sink,
        )
        res = client.submit_job("run_luau", {"code": "x"}, wait=15, dm="server")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason"], "peer_busy")
        self.assertEqual(res["error"], "A matching DataModel peer is executing another job.")
        # A busy peer must never be mislabelled as disconnected, and no job is posted.
        self.assertEqual(sink.get("count", 0), 0)

    def test_submit_job_says_no_peer_when_no_server_peer(self):
        sink = {}
        client = self._fake_dispatch_client([], sink)
        res = client.submit_job("run_luau", {"code": "x"}, wait=15, dm="server")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason"], "no_peer")
        self.assertEqual(sink.get("count", 0), 0)

    def test_submit_job_distinguishes_busy_client_peer_from_absent_client(self):
        sink = {}
        client = self._fake_dispatch_client(
            [{"peerId": "c1", "dm": "client", "online": True, "busy": True, "ageSeconds": 8.0}],
            sink,
        )
        busy = client.submit_job("run_luau", {"code": "x"}, wait=15, dm="client")
        self.assertEqual(busy["reason"], "peer_busy")
        # Now genuinely absent: fall back to the client-specific reason.
        client.direct_dispatch = lambda action, payload: {"peers": []} if action == "peers" else {}
        absent = client.submit_job("run_luau", {"code": "x"}, wait=15, dm="client")
        self.assertEqual(absent["reason"], "no_client_peer")

    def test_submit_job_posts_when_an_idle_server_peer_exists(self):
        sink = {}
        client = self._fake_dispatch_client(
            [{"peerId": "p1", "dm": "server", "online": True, "busy": False, "ageSeconds": 1.0}],
            sink,
        )
        res = client.submit_job("run_luau", {"code": "x"}, wait=15, dm="server")
        self.assertEqual(res["status"], "done")
        self.assertEqual(sink["count"], 1)
        # The job-watchdog margin is applied to server/client run_luau dispatches
        # and floored at 30s so a short probe is always reaped after its plugin.
        self.assertEqual(sink["body"]["timeout"], 30.0)  # min(120, max(30, 15 + 5))

    def test_server_job_watchdog_margin_and_cap(self):
        # body["timeout"] = min(120, max(30, wait + 5)): the +5 dispatch margin,
        # floored at 30s and capped at 120s. The plugin's bounded _timeout probe
        # therefore always fires before the server-side watchdog does.
        cases = [
            (15, 30.0),    # 15 + 5 = 20 -> floored to 30
            (60, 65.0),    # 60 + 5 = 65, within cap
            (115, 120.0),  # 115 + 5 = 120, exactly at cap
            (200, 120.0),  # clamped to 120
        ]
        for wait, expected in cases:
            sink = {}
            client = self._fake_dispatch_client(
                [{"peerId": "p1", "dm": "server", "online": True, "busy": False, "ageSeconds": 1.0}],
                sink,
            )
            res = client.submit_job("run_luau", {"code": "x"}, wait=wait, dm="server")
            self.assertEqual(res["status"], "done", f"wait={wait}")
            self.assertEqual(sink["body"]["timeout"], expected, f"wait={wait} watchdog mismatch")

    # -- MCP-side: execute_luau timeout math & margins --

    def _capture_submit(self, client):
        sink = {}
        def fake_submit(*a, **k):
            sink["args"] = (a, k)
            return {"status": "done", "id": "j", "result": {"returned": "{}", "stdout": "", "stderr": ""}}
        return sink, mock.patch.object(client, "submit_job", side_effect=fake_submit)

    def test_execute_luau_timeout_math_and_dispatch_margin(self):
        client = BridgeClient()
        sink, patcher = self._capture_submit(client)
        with patcher:
            execute_tool(client, "execute_luau",
                         {"code": "local t0=os.clock(); task.wait(10); return {elapsed=os.clock()-t0}",
                          "timeout": 10, "dm": "server", "validateSyntax": False})
        pos, kw = sink["args"]
        self.assertEqual(kw["dm"], "server")
        # Plugin probe gets the requested timeout; the MCP side waits timeout + 5 (capped 120).
        self.assertEqual(pos[1]["_timeout"], 10.0)
        self.assertEqual(kw["wait"], 15.0)

    def test_execute_luau_timeout_clamped_to_120(self):
        client = BridgeClient()
        sink, patcher = self._capture_submit(client)
        with patcher:
            execute_tool(client, "execute_luau",
                         {"code": "task.wait(1)", "timeout": 300, "dm": "server", "validateSyntax": False})
        pos, kw = sink["args"]
        self.assertEqual(pos[1]["_timeout"], 120.0)
        self.assertEqual(kw["wait"], 120.0)  # min(120, 120 + 5)

    # -- MCP-side: playtest (death/respawn) probes share the same margin --

    def test_playtest_probes_use_probe_timeout_and_dispatch_margin(self):
        # The death/respawn / clock-progression probes the user reported failing are
        # submitted through run_playtest_scenario as server/client run_luau jobs. They
        # must inherit the same bounded _timeout and +5s dispatch margin (PR #8).
        captured = []
        def fake_submit(*a, **k):
            captured.append((a, k))
            return {"status": "done", "id": "j", "result": {"returned": "{}", "stdout": "", "stderr": ""}}
        client = BridgeClient()
        client.peers = lambda: {"peers": [
            {"peerId": "srv", "dm": "server", "online": True, "busy": False, "ageSeconds": 1.0,
             "playerCount": 1, "hasClient": True},
            {"peerId": "cli", "dm": "client", "online": True, "busy": False, "ageSeconds": 1.0},
        ]}
        with mock.patch.object(client, "submit_job", side_effect=fake_submit):
            execute_tool(client, "run_playtest_scenario",
                         {"mode": "play", "serverCode": "task.wait(2)", "clientCode": "task.wait(2)",
                          "timeout": 30, "warmupSeconds": 0})
        probes = [(a, k) for (a, k) in captured if a and a[0] == "run_luau"]
        self.assertEqual(len(probes), 2, msg=[(a, k) for (a, k) in captured])
        for (a, k) in probes:
            self.assertEqual(a[1]["_timeout"], 30.0)
            self.assertEqual(k["wait"], 35.0)  # min(120, 30 + 5)
            self.assertIn(k["dm"], ("server", "client"))

    # -- Server-side: a long (>=10s) job on a stale, busy peer must survive --

    def _new_state(self):
        tmp = tempfile.mkdtemp(prefix="arena-server-dm-")
        return BridgeState(state_dir=tmp), tmp

    def test_reaper_keeps_running_job_whose_peer_is_stale_and_busy(self):
        st, tmp = self._new_state()
        try:
            peer = st.record_poll({"peer": ["srv"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
            job, _done = st.enqueue_job("run_luau", {"code": "task.wait(10)"}, dm="server", timeout=60)
            with st.lock:
                stale_at = time.time() - (bridge_server.PEER_ONLINE_WINDOW + 3)
                st.jobs[job["id"]].update({"status": "running", "claimedBy": peer["peerId"],
                                           "claimed": stale_at})
                st.peers[peer["peerId"]]["lastPoll"] = stale_at  # stale: past PEER_ONLINE_WINDOW
            # The heartbeat is stale, but a busy peer must still read as online + busy.
            with st.lock:
                rows = st._active_peers_unlocked()
            row = next(p for p in rows if p["peerId"] == peer["peerId"])
            self.assertTrue(row["online"])
            self.assertTrue(row["busy"])
            self.assertEqual(row["currentJobId"], job["id"])
            # A reaper sweep must NOT orphan-requery or time out the in-flight job.
            st.reap_jobs()
            with st.lock:
                self.assertEqual(st.jobs[job["id"]]["status"], "running")
            # And the playtest eviction must not tear the busy worker down.
            self.assertEqual(st.evict_playtest_peers("playtest_job_completed")["evictedPeers"], 0)
        finally:
            st._reaper_stop.set()
            st.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ten_second_server_probe_repeatability_and_audit_correlation(self):
        for i in range(5):
            st, tmp = self._new_state()
            try:
                peer = st.record_poll({"peer": ["srv"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
                job, done = st.enqueue_job(
                    "run_luau",
                    {"code": "local t0=os.clock(); task.wait(10); return {elapsed=os.clock()-t0}"},
                    dm="server", timeout=30)
                claimed = st.poll_for_job(peer, wait_seconds=0.01)
                self.assertEqual(claimed["id"], job["id"], f"run {i}: job not claimed")
                # Simulate the runtime returning after the (real) 10s wait.
                st.complete_job({"id": job["id"], "ok": True,
                                 "result": {"returned": '{"elapsed":10.0}', "stdout": "", "stderr": ""},
                                 "peerId": peer["peerId"], "dm": "server"})
                self.assertTrue(done.is_set(), f"run {i}: completion event not signalled")
                final = st.direct_dispatch("get_job", {"id": job["id"]})
                self.assertEqual(final["status"], "done", f"run {i}: expected done, got {final.get('status')}")
                self.assertEqual(final.get("claimedBy"), peer["peerId"])
                decoded = json.loads(final["result"]["returned"])
                self.assertAlmostEqual(decoded["elapsed"], 10.0, places=1)
            finally:
                st._reaper_stop.set()
                st.tunnel.stop()
                shutil.rmtree(tmp, ignore_errors=True)

    def test_failed_ten_second_probe_carries_audit_sequence_to_waiter(self):
        st, tmp = self._new_state()
        try:
            peer = st.record_poll({"peer": ["srv"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
            job, done = st.enqueue_job("run_luau", {"code": "task.wait(10)"}, dm="server", timeout=30)
            st.poll_for_job(peer, wait_seconds=0.01)
            st.complete_job({"id": job["id"], "ok": False,
                             "error": "probe_timeout: timed out waiting for runtime result; probe was cleaned up",
                             "peerId": peer["peerId"], "dm": "server"})
            self.assertTrue(done.is_set())
            final = st.direct_dispatch("get_job", {"id": job["id"]})
            self.assertEqual(final["status"], "error")
            self.assertEqual(final["error"].split(":", 1)[0], "probe_timeout")
            self.assertIsInstance(final.get("auditSeq"), int)
            # The returned audit sequence must point at a real audit row.
            seqs = [e.get("seq") for e in st.telemetry.audit.tail(50)["entries"]]
            self.assertIn(final["auditSeq"], seqs)
        finally:
            st._reaper_stop.set()
            st.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_completed_job_touches_peer_liveness_no_post_probe_gap(self):
        """A peer that just completed a long job must be routable immediately.

        Live evidence (2026-12-05, Studio play session): during a 10s server
        probe the plugin cannot poll, so lastPoll ages past PEER_ONLINE_WINDOW;
        the instant the job completed, /api/peers reported online=False
        ageSeconds=10.25 and an immediate follow-up execute_luau raced into a
        no_peer gap until the next poll landed (~2s later). The completion
        answer itself is proof of liveness, so complete_job touches lastPoll.
        """
        st, tmp = self._new_state()
        try:
            peer = st.record_poll({"peer": ["srv"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
            job, done = st.enqueue_job("run_luau", {"code": "task.wait(10)"}, dm="server", timeout=30)
            st.poll_for_job(peer, wait_seconds=0.01)
            # Heartbeat starvation while busy: the plugin cannot poll mid-job.
            with st.lock:
                st.peers[peer["peerId"]]["lastPoll"] = time.time() - (bridge_server.PEER_ONLINE_WINDOW + 0.25)
            st.complete_job({"id": job["id"], "ok": True,
                             "result": {"returned": '{"elapsed":10.0}', "stdout": "", "stderr": ""},
                             "peerId": peer["peerId"], "dm": "server"})
            self.assertTrue(done.is_set())
            # Right after completion the peer must satisfy the submit_job live
            # filter (online, not busy, ageSeconds <= PEER_ONLINE_WINDOW) so an
            # immediate follow-up submit cannot hit the no_peer gap.
            with st.lock:
                rows = st._active_peers_unlocked()
            row = next(p for p in rows if p["peerId"] == peer["peerId"])
            self.assertTrue(row["online"], "peer reads offline right after completing a job")
            self.assertLess(float(row["ageSeconds"]), 5.0)
            self.assertFalse(row["busy"])
        finally:
            st._reaper_stop.set()
            st.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_idle_peer_in_plugin_backoff_gap_stays_online(self):
        """Regression: a healthy Studio read as offline between polls.

        The plugin refreshes `lastPoll` throughout the server's 8s
        long-poll, but after an empty poll it idle-backs-off (up to
        ~5.25s, plus a 3s wait on its HTTP-error path) before polling
        again. The old 5.0s PEER_ONLINE_WINDOW expired in the tail of
        that legitimate gap, so /api/state reported studio_connected=
        False — the dashboard's permanent "Waiting for Studio" — for a
        peer that was polling happily all along. The window must cover
        the gap (an 8s-old heartbeat is a live idle peer) while still
        expiring for a peer that really has gone away.
        """
        st, tmp = self._new_state()
        try:
            peer = st.record_poll({"peer": ["srv"], "dm": ["edit"], "place": ["Test"], "placeId": ["1"]})
            # 8s since the last refresh: past the old window, inside the
            # plugin's worst legitimate idle gap (backoff + error wait).
            with st.lock:
                st.peers[peer["peerId"]]["lastPoll"] = time.time() - 8.0
                rows = st._active_peers_unlocked()
                online, _summary = st.legacy_studio_summary_unlocked()
            row = next(p for p in rows if p["peerId"] == peer["peerId"])
            self.assertTrue(row["online"], "idle peer in its plugin backoff gap reads offline")
            self.assertTrue(online, "legacy studio summary disagrees: dashboard would say offline")
            # ...but a peer silent for longer than the window is gone.
            with st.lock:
                st.peers[peer["peerId"]]["lastPoll"] = time.time() - (bridge_server.PEER_ONLINE_WINDOW + 1.0)
                rows = st._active_peers_unlocked()
                online, _summary = st.legacy_studio_summary_unlocked()
            row = next(p for p in rows if p["peerId"] == peer["peerId"])
            self.assertFalse(row["online"])
            self.assertFalse(online)
        finally:
            st._reaper_stop.set()
            st.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_completed_job_touch_does_not_resurrect_evicted_peer(self):
        st, tmp = self._new_state()
        try:
            peer = st.record_poll({"peer": ["srv"], "dm": ["server"], "place": ["Test"], "placeId": ["1"]})
            job, done = st.enqueue_job("run_luau", {"code": "task.wait(10)"}, dm="server", timeout=30)
            st.poll_for_job(peer, wait_seconds=0.01)
            with st.lock:
                st.peers.pop(peer["peerId"])  # peer vanished (Studio stopped) before answering
            st.complete_job({"id": job["id"], "ok": True,
                             "result": {"returned": '{"elapsed":10.0}', "stdout": "", "stderr": ""},
                             "peerId": peer["peerId"], "dm": "server"})
            self.assertTrue(done.is_set())
            with st.lock:
                self.assertNotIn(peer["peerId"], st.peers)  # no zombie peer row
        finally:
            st._reaper_stop.set()
            st.tunnel.stop()
            shutil.rmtree(tmp, ignore_errors=True)


class TestWorkflowLeaseContention(unittest.TestCase):
    """Lease races at the exact expiry boundary, lapsed-owner renew/release,
    collaborator subtask arbitration, and the heartbeat vs lease-expiry split.

    All deterministic: bus_core._now is scripted instead of sleeping, so the
    inclusive `expiresAt <= now` and `>= offline_seconds` boundaries are pinned
    exactly rather than approximately.
    """

    def setUp(self):
        import bus_core
        self.bus_core = bus_core
        self.clock = {"t": 1_000_000.0}
        self._orig_now = bus_core._now
        bus_core._now = lambda: self.clock["t"]
        self.tmp = tempfile.mkdtemp(prefix="arena-lease-")
        self.bus = AgentBus(path=os.path.join(self.tmp, "bus.json"))

    def tearDown(self):
        self.bus_core._now = self._orig_now
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _advance(self, seconds: float) -> None:
        self.clock["t"] += seconds

    def _agent(self, name: str) -> dict:
        return self.bus.handle({"action": "register", "name": name, "role": "builder"})

    def _task(self, owner_id: str, title: str = "task", subtasks=None) -> dict:
        payload = {"action": "task_create", "title": title, "createdBy": owner_id}
        if subtasks:
            payload["subtasks"] = subtasks
        return self.bus.handle(payload)

    def test_claim_refused_one_tick_before_expiry_allowed_exactly_at_expiry(self):
        a, b = self._agent("Alice"), self._agent("Bob")
        task = self._task(a["id"])
        self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 600})
        expires = self.bus.tasks[task["id"]]["lease"]["expiresAt"]
        # One tick before the boundary the lease is still exclusive.
        self.clock["t"] = expires - 0.001
        with self.assertRaises(ValueError) as ctx:
            self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": b["id"]})
        self.assertIn("already claimed by", str(ctx.exception))
        # At exactly expiresAt (inclusive <=) the lapse is applied first, then Bob wins.
        self.clock["t"] = expires
        taken = self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": b["id"], "leaseSeconds": 600})
        self.assertEqual(taken["assignee"], b["id"])
        self.assertEqual(taken["lease"]["owner"], b["id"])
        self.assertEqual(taken["leaseExpiries"], 1)
        self.assertEqual(taken["lease"]["expiresAt"], expires + 600)
        lapses = [e for e in self.bus.events if e["kind"] == "task.lease_expired"]
        self.assertEqual(len(lapses), 1)
        self.assertEqual(lapses[0]["data"]["previousAssignee"], a["id"])

    def test_lapsed_owner_cannot_renew_or_release_but_can_reclaim(self):
        a, b = self._agent("Alice"), self._agent("Bob")
        task = self._task(a["id"])
        self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 600})
        self._advance(601)
        with self.assertRaises(ValueError) as renew_ctx:
            self.bus.handle({"action": "task_renew", "taskId": task["id"], "agentId": a["id"]})
        self.assertIn("Only a current task or participant lease owner", str(renew_ctx.exception))
        with self.assertRaises(ValueError) as rel_ctx:
            self.bus.handle({"action": "task_release", "taskId": task["id"], "agentId": a["id"]})
        self.assertIn("Only the current unexpired lease owner", str(rel_ctx.exception))
        # The lease really lapsed: Alice may simply claim again.
        back = self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 600})
        self.assertEqual(back["assignee"], a["id"])
        self.assertEqual(back["leaseExpiries"], 1)
        # One more lap and the next waiter takes over.
        self._advance(601)
        taken = self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": b["id"]})
        self.assertEqual(taken["assignee"], b["id"])
        self.assertEqual(taken["leaseExpiries"], 2)

    def test_collaborators_get_distinct_subtasks_and_cannot_steal_active_one(self):
        a, b, c, d, e = (self._agent(n) for n in ("Alice", "Bob", "Cara", "Dan", "Eve"))
        task = self._task(a["id"], subtasks=["s1", "s2", "s3"])
        sub_ids = [s["id"] for s in task["subtasks"]]
        self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 600})
        second = self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": b["id"], "leaseSeconds": 1200})
        self.assertEqual(second["assignees"], [a["id"], b["id"]])
        self.assertEqual(second["participants"][b["id"]]["activeSubtaskId"], sub_ids[1])
        # A fresh collaborator cannot request a subtask another lease holds.
        with self.assertRaises(ValueError) as steal:
            self.bus.claim_task(task["id"], c["id"], 1200, sub_ids[0])
        self.assertIn("unavailable or already assigned", str(steal.exception))
        # ...but she may claim without one and gets the first free subtask.
        third = self.bus.claim_task(task["id"], c["id"], 1200)
        self.assertEqual(third["participants"][c["id"]]["activeSubtaskId"], sub_ids[2])
        # A fourth waiter finds every subtask leased.
        with self.assertRaises(ValueError) as full:
            self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": d["id"]})
        self.assertIn("unavailable or already assigned", str(full.exception))
        # Alice's lapsed lease frees her subtask back into the pool (Bob and
        # Cara, on longer leases, keep theirs). Expiry is lazy: it is applied
        # by the next mutating call, so force it here before reading state.
        self._advance(601)
        self.bus._expire_leases_unlocked()
        row = self.bus.tasks[task["id"]]
        self.assertEqual(row["subtasks"][0]["status"], "todo")
        self.assertIsNone(row["subtasks"][0]["assignee"])
        taken = self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": e["id"], "leaseSeconds": 1200})
        self.assertEqual(taken["participants"][e["id"]]["activeSubtaskId"], sub_ids[0])
        self.assertEqual(taken["subtasks"][0]["assignee"], e["id"])

    def test_sweep_releases_exactly_at_offline_threshold_not_before(self):
        a = self._agent("Alice")
        task = self._task(a["id"])
        self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 3600})
        t0 = self.clock["t"]
        # 899.5 s of silence is below the threshold: the task is kept.
        self.clock["t"] = t0 + 899.5
        kept = self.bus.sweep_stale(offline_seconds=900.0, now=self.clock["t"])
        self.assertEqual(kept["tasksReaped"], 0)
        self.assertEqual(self.bus.tasks[task["id"]]["status"], "in_progress")
        # Exactly 900 s of silence (inclusive >=) is stale: back to the queue.
        self.clock["t"] = t0 + 900.0
        swept = self.bus.sweep_stale(offline_seconds=900.0, now=self.clock["t"])
        self.assertEqual(swept["tasksReaped"], 1)
        self.assertEqual(swept["released"][0]["taskId"], task["id"])
        self.assertEqual(swept["released"][0]["previousAssignee"], a["id"])
        self.assertTrue(swept["alerted"])
        row = self.bus.tasks[task["id"]]
        self.assertEqual(row["status"], "todo")
        self.assertIsNone(row["lease"])
        self.assertEqual(row["leaseExpiries"], 1)
        self.assertTrue(any(h["action"] == "reaped" for h in row["history"]))

    def test_heartbeat_blocks_sweep_but_not_lease_expiry(self):
        a = self._agent("Alice")
        task = self._task(a["id"])
        self.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": a["id"], "leaseSeconds": 60})
        t0 = self.clock["t"]
        self.clock["t"] = t0 + 30
        self.bus.handle({"action": "heartbeat", "agentId": a["id"]})
        # 31 s after the heartbeat the agent is nowhere near the sweep
        # threshold, but its 60 s lease has already lapsed: the time-based
        # expiry path releases the task even though the agent is live.
        self.clock["t"] = t0 + 61
        result = self.bus.sweep_stale(offline_seconds=900.0, now=self.clock["t"])
        self.assertEqual(result["tasksReaped"], 0)
        self.assertEqual(result["agents"], [])
        row = self.bus.tasks[task["id"]]
        self.assertEqual(row["status"], "todo")
        self.assertIsNone(row["lease"])
        self.assertEqual(row["leaseExpiries"], 1)


class TestLuauOfflineSafety(unittest.TestCase):
    def test_unavailable_toolchain_does_not_dispatch_to_studio(self):
        from mcp_core import MCPDispatcher
        client = BridgeClient(read_only=True)
        dispatcher = MCPDispatcher(client)
        with mock.patch("mcp_core._find_tool_binary", return_value=None), mock.patch.object(client, "submit_job") as submit:
            response = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "luau_check", "arguments": {"code": "return 1"}}})
            result = response["result"]["structuredContent"]
            self.assertFalse(result["ok"])
            self.assertFalse(result["toolchainAvailable"])
            self.assertEqual(result["results"][0]["reason"], "toolchain_unavailable")
            submit.assert_not_called()

    def test_compiler_only_reports_missing_global_analysis(self):
        from mcp_core import check_luau_source
        def binary(name):
            return "/fake/luau-compile" if name == "luau-compile" else None
        proc = mock.Mock(returncode=0)
        with mock.patch("mcp_core._find_tool_binary", side_effect=binary), mock.patch("mcp_core.subprocess.run", return_value=proc):
            result = check_luau_source("return unknownGlobal")
        self.assertTrue(result["ok"])  # Only available checks passed, not proof of global validity.
        self.assertEqual(result["checksPerformed"], {"syntax": True, "undefinedGlobals": False, "unusedLocals": False})
        self.assertIn("analyzer unavailable", result["warnings"][0])

    def test_tool_discovery_skips_incompatible_bundled_binaries(self):
        from mcp_core import _find_tool_binary
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = root / "tools"
            tools.mkdir()
            linux = tools / "luau-compile"
            linux.write_bytes(b"\x7fELF" + b"fake")
            linux.chmod(0o755)
            exe = tools / "luau-compile.exe"
            exe.write_bytes(b"MZfake")
            exe.chmod(0o755)
            with mock.patch("mcp_core.__file__", str(root / "mcp_core.py")), mock.patch("shutil.which", return_value=None):
                with mock.patch("mcp_core.sys.platform", "win32"):
                    self.assertEqual(_find_tool_binary("luau-compile"), str(exe))
                with mock.patch("mcp_core.sys.platform", "darwin"):
                    self.assertIsNone(_find_tool_binary("luau-compile"))
                with mock.patch("mcp_core.sys.platform", "linux"):
                    self.assertEqual(_find_tool_binary("luau-compile"), str(linux))

    def test_tool_discovery_never_changes_executable_permissions(self):
        from mcp_core import _find_tool_binary
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            binary = root / "tools" / "luau-compile"
            binary.write_text("not executable")
            binary.chmod(0o600)
            with mock.patch("mcp_core.__file__", str(root / "mcp_core.py")), mock.patch("shutil.which", return_value=None), mock.patch("os.chmod") as chmod:
                self.assertIsNone(_find_tool_binary("luau-compile"))
                chmod.assert_not_called()
            self.assertEqual(binary.stat().st_mode & 0o777, 0o600)


class TestOnboardingAudit(unittest.TestCase):
    def test_cycles_duplicates_missing_fields_and_pagination(self):
        from onboarding_auditor import audit_onboarding_plan
        items = [
            {"id": "start", "objective": "Do one action", "completionEvidence": "Server event", "recovery": "Retry", "prerequisites": ["finish", "missing", "missing", "duplicate"]},
            {"id": "finish", "objective": "Finish", "completionEvidence": "Server state", "recovery": "Resume", "prerequisites": ["start"]},
            {"id": "self", "objective": "", "completionEvidence": "server", "recovery": "", "prerequisites": ["self"]},
            {"id": "duplicate", "objective": "A", "completionEvidence": "state", "recovery": "retry"},
            {"id": "duplicate", "objective": "B", "completionEvidence": "state", "recovery": "retry"},
        ]
        whole = audit_onboarding_plan(items, limit=100)
        self.assertFalse(whole["ok"])
        self.assertEqual([x["code"] for x in whole["issues"]],
                         ["unknown_prerequisite", "duplicate_prerequisite", "ambiguous_prerequisite", "missing_field", "missing_field", "duplicate_id", "prerequisite_cycle", "prerequisite_cycle"])
        self.assertEqual([x["ids"] for x in whole["issues"] if x["code"] == "prerequisite_cycle"], [["start", "finish"], ["self"]])
        paged, cursor = [], 0
        while cursor is not None:
            page = audit_onboarding_plan(items, cursor=cursor, limit=2)
            paged.extend(page["issues"])
            cursor = page["nextCursor"]
        self.assertEqual(paged, whole["issues"])
        self.assertEqual(audit_onboarding_plan(items, cursor=999)["issues"], [])
        valid = [{"id": "start", "objective": "Move", "completionEvidence": "Server state", "recovery": "Retry"},
                 {"id": "next", "objective": "Collect", "completionEvidence": "Server verifies", "recovery": "Rejoin", "prerequisites": ["start"]}]
        self.assertTrue(audit_onboarding_plan(valid)["ok"])
        self.assertIn("Structural checks only", audit_onboarding_plan(valid)["warnings"][0])

    def test_bounded_and_malformed_inputs(self):
        from onboarding_auditor import audit_onboarding_plan
        for milestones, cursor, limit in (([], 0, 50), ([{}], 0, 50), ([{"id": " a "}], 0, 50),
                                           ([{"id": "a", "objective": None}], 0, 50),
                                           ([{"id": "a", "prerequisites": [" x "]}], 0, 50),
                                           ([{"id": "a", "prerequisites": ["x"] * 21}], 0, 50),
                                           ([{"id": "a"}] * 101, 0, 50), ([{"id": "a"}], True, 50),
                                           ([{"id": "a"}], 0, 101)):
            with self.assertRaises(ValueError):
                audit_onboarding_plan(milestones, cursor, limit)

    def test_read_only_dispatch_without_peer(self):
        from mcp_core import MCPDispatcher, is_tool_call_read_only
        client = BridgeClient(read_only=True)
        dispatcher = MCPDispatcher(client)
        args = {"milestones": [{"id": "first", "objective": "Try", "completionEvidence": "Server", "recovery": "Retry"}]}
        self.assertTrue(is_tool_call_read_only("audit_onboarding_plan", args))
        with mock.patch.object(client, "submit_job") as jobs:
            result = dispatcher._handle_one({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "audit_onboarding_plan", "arguments": args}})
            self.assertTrue(result["result"]["structuredContent"]["ok"])
            jobs.assert_not_called()


class TestLocalizationAudit(unittest.TestCase):
    def test_offline_checks_and_pagination(self):
        from mcp_core import is_tool_call_read_only
        entries = [
            {"key": "reward", "source": "Earn {amount} for {player} {{literal}}", "translations": {"fr": "{player} gagne {amount} {{littéral}}", "th": "ได้ {amount}"}},
            {"key": "reward", "source": "Welcome {player}", "translations": {"fr": "Bonjour {other}", "th": "  "}},
        ]
        args = {"entries": entries, "locales": ["fr", "th"], "limit": 2}
        self.assertTrue(is_tool_call_read_only("audit_localization", args))
        page = execute_tool(None, "audit_localization", args)
        self.assertFalse(page["ok"])
        self.assertEqual(page["totalIssues"], 4)
        self.assertEqual(page["issues"][0]["missing"], ["player"])
        self.assertEqual(page["issues"][1]["code"], "duplicate_key")
        next_page = execute_tool(None, "audit_localization", dict(args, cursor=page["nextCursor"]))
        self.assertEqual(next_page["issues"][0]["missing"], ["player"])
        self.assertEqual(next_page["issues"][0]["extra"], ["other"])
        self.assertEqual(next_page["issues"][1]["code"], "missing_translation")
        self.assertIsNone(next_page["nextCursor"])
        self.assertEqual(execute_tool(None, "audit_localization", dict(args, cursor=99))["issues"], [])
        self.assertIn("not validate", page["limitations"][1])
        valid = execute_tool(None, "audit_localization", {"entries": [entries[0]], "locales": ["fr"]})
        self.assertTrue(valid["ok"])
        self.assertEqual(valid["totalIssues"], 0)

    def test_roblox_parameters_and_review_diagnostics(self):
        from localization_auditor import audit_localization
        entry = {"key": "race", "source": "{race_time:fixed} seconds and {1:num}",
                 "translations": {"es": "{1:num} y {race_time:fixed} segundos"}}
        self.assertTrue(audit_localization([entry], ["es"])["ok"])
        string_entry = {"key": "place", "source": "I am from {Place_Name:translate}",
                        "translations": {"es": "Soy de {Place_Name:translate}"}}
        self.assertTrue(audit_localization([string_entry], ["es"])["ok"])

        mixed = {"key": "mixed", "source": "{race_time:fixed} at {Place_Name:translate}",
                 "translations": {"es": "{Place_Name:translate}: {race_time:fixed}"}}
        mixed_result = audit_localization([mixed], ["es"])
        self.assertEqual([issue["code"] for issue in mixed_result["issues"]], [
            "mixed_parameter_types", "mixed_parameter_types",
        ])
        self.assertEqual([issue["field"] for issue in mixed_result["issues"]], ["source", "translation"])
        for issue in mixed_result["issues"]:
            self.assertEqual(issue["numberParameters"], ["race_time"])
            self.assertEqual(issue["stringParameters"], ["Place_Name"])

        changed = dict(entry, translations={"es": "{1:int} y {race_time} segundos"})
        result = audit_localization([changed], ["es"], limit=1)
        self.assertEqual(result["totalIssues"], 2)
        self.assertEqual(result["issues"][0]["code"], "format_mismatch")
        self.assertEqual(result["issues"][0]["parameter"], "1")
        self.assertEqual(result["issues"][0]["sourceFormats"], ["num"])
        self.assertEqual(result["issues"][0]["translationFormats"], ["int"])
        following = audit_localization([changed], ["es"], cursor=result["nextCursor"], limit=1)
        self.assertEqual(following["issues"][0]["parameter"], "race_time")
        self.assertEqual(following["issues"][0]["translationFormats"], [""])
        unsupported = audit_localization([{"key": "x", "source": "{x:unknown}", "translations": {"es": "{x:unknown} and {broken"}}], ["es"])
        self.assertFalse(unsupported["ok"])
        self.assertEqual([i["code"] for i in unsupported["issues"]], ["unsupported_placeholder"] * 3)
        self.assertEqual([i["field"] for i in unsupported["issues"]], ["source", "translation", "translation"])
        missing = audit_localization([dict(string_entry, translations={"es": "{1:num}"})], ["es"])
        self.assertEqual(missing["issues"][0]["missing"], ["Place_Name"])
        self.assertEqual(missing["issues"][0]["extra"], ["1"])
        large = audit_localization([{"key": "x", "source": "{" * 3999 + "x", "translations": {"es": "ok"}}], ["es"], cursor=10000)
        self.assertEqual(large["issues"], [])
        self.assertFalse(large["ok"])  # The final unmatched brace is reported even off-page.
        many = audit_localization([{"key": "x", "source": "ok", "translations": {"es": "}a" * 2000}}], ["es"], cursor=1999, limit=2)
        self.assertEqual(many["totalIssues"], 2000)
        self.assertEqual(len(many["issues"]), 1)
        self.assertFalse(many["ok"])

    def test_invalid_and_bounded_inputs(self):
        from localization_auditor import audit_localization
        good = {"key": "x", "source": "hi", "translations": {"fr": "salut"}}
        for entries, locales, cursor, limit in (([], ["fr"], 0, 1), ([good] * 201, ["fr"], 0, 1),
                ([good], [], 0, 1), ([good], ["fr", "fr"], 0, 1), ([good], ["fr"], -1, 1),
                ([good], ["fr"], 0, 201), ([{"key": "x", "source": "a", "translations": {"fr": None}}], ["fr"], 0, 1),
                ([dict(good, source="x" * 4001)], ["fr"], 0, 1)):
            with self.assertRaises(ValueError):
                audit_localization(entries, locales, cursor, limit)
        from mcp_core import search_skills_helper, apply_skill_helper
        self.assertIn("roblox-localization", [item["name"] for item in search_skills_helper("localization", limit=100)["results"]])
        self.assertIn("audit_localization", apply_skill_helper("roblox-localization")["instructions"])

    def test_native_roblox_csv_maps_locale_columns_context_and_physical_rows(self):
        from localization_auditor import audit_roblox_localization_csv

        csv_text = (
            "Source,Context,Example,Key,Location,fr-fr,th\n"
            '"Earn {amount}, coins",Shop.Reward,"Displayed, after claim",reward,Workspace.Reward,'
            '"Gagnez {amount} pièces","ได้ {amount} เหรียญ"\n'
            '"Earn {amount}, coins",Shop.Reward,"duplicate context",duplicate-id,Workspace.Reward,'
            '"Gagnez {other} pièces",\n'
            '"Welcome {player}",Menu.Welcome,"Welcome button",,StarterGui.Menu,'
            '"Bienvenue {player}",\n'
            '"Welcome {player}",Dialog.Welcome,"Welcome popup",,StarterGui.Dialog,'
            '"Salut {player}",\n'
        )
        first = audit_roblox_localization_csv(csv_text, ["fr-fr", "th"], limit=2)
        self.assertEqual(first["inputFormat"], "roblox-cloud-localization-csv")
        self.assertEqual(first["entriesChecked"], 4)
        self.assertEqual(first["totalIssues"], 5)
        self.assertFalse(first["ok"])
        self.assertEqual(first["issues"][0]["code"], "duplicate_source_context")
        self.assertEqual(first["issues"][0]["csvRow"], 3)
        self.assertEqual(first["issues"][0]["firstCsvRow"], 2)
        self.assertEqual(first["issues"][1]["code"], "placeholder_mismatch")
        self.assertEqual(first["issues"][1]["csvRow"], 3)
        self.assertEqual(first["nextCursor"], 2)

        following = audit_roblox_localization_csv(
            csv_text, ["fr-fr", "th"], cursor=first["nextCursor"], limit=10)
        self.assertEqual([issue["code"] for issue in following["issues"]], [
            "missing_translation", "missing_translation", "missing_translation",
        ])
        self.assertEqual([issue["csvRow"] for issue in following["issues"]], [3, 4, 5])
        self.assertNotIn("key", following["issues"][1])  # Native CSV Key is optional.
        self.assertIsNone(following["nextCursor"])

    def test_csv_file_adapter_is_read_only_and_uses_safe_import_roots(self):
        from mcp_core import (
            TOOL_MAP, is_tool_call_read_only, search_tools_helper,
            validate_action_arguments, validate_arguments,
        )
        from localization_auditor import MAX_LOCALIZATION_CSV_BYTES

        with tempfile.TemporaryDirectory(prefix="arena-localization-csv-") as temp:
            path = Path(temp) / "table.CSV"
            path.write_bytes(b"\xef\xbb\xbfSource,Key,fr-fr\r\nHello,welcome,Bonjour\r\n")
            args = {"csvPath": str(path), "locales": ["fr-fr"]}
            schema = TOOL_MAP["audit_localization"]["inputSchema"]
            self.assertEqual(len(schema["oneOf"]), 3)
            self.assertEqual(validate_arguments(schema, args), "")
            self.assertEqual(validate_action_arguments("audit_localization", args), "")
            self.assertTrue(is_tool_call_read_only("audit_localization", args))
            self.assertEqual(search_tools_helper("native localization CSV")["results"][0]["name"],
                             "audit_localization")
            result = execute_tool(None, "audit_localization", args)
            self.assertTrue(result["ok"], result["issues"])
            self.assertEqual(result["inputFormat"], "roblox-cloud-localization-csv")
            self.assertEqual(result["entriesChecked"], 1)

            inline_args = {
                "csvText": "Source,fr-fr\nHello,Bonjour\n",
                "locales": ["fr-fr"],
            }
            self.assertEqual(validate_action_arguments("audit_localization", inline_args), "")
            inline = execute_tool(None, "audit_localization", inline_args)
            self.assertTrue(inline["ok"], inline["issues"])

            oversized = Path(temp) / "oversized.csv"
            oversized.write_bytes(b"x" * (MAX_LOCALIZATION_CSV_BYTES + 1))
            oversized_args = {"csvPath": str(oversized), "locales": ["fr-fr"]}
            self.assertIn("2 MiB", validate_action_arguments("audit_localization", oversized_args))
            with self.assertRaisesRegex(ValueError, "2 MiB"):
                execute_tool(None, "audit_localization", oversized_args)

        for invalid in (
            {"locales": ["fr"]},
            {"entries": [], "csvText": "Source,fr\nA,a\n", "locales": ["fr"]},
            {"csvPath": "/etc/passwd", "locales": ["fr"]},
        ):
            self.assertTrue(validate_action_arguments("audit_localization", invalid))
        self.assertTrue(is_tool_call_read_only("audit_localization", {"csvPath": "/etc/passwd"}))

    def test_csv_adapter_rejects_unsupported_headers_and_bounded_input_overflow(self):
        from localization_auditor import (
            MAX_LOCALIZATION_CSV_BYTES, MAX_LOCALIZATION_CSV_ROWS,
            audit_roblox_localization_csv,
        )

        for csv_text, locales in (
            ("Key,fr\nhello,bonjour\n", ["fr"]),
            ("Source,fr-fr\nHello,Bonjour\n", ["fr"]),
            ("Source,source,fr\nHello,Hello,bonjour\n", ["fr"]),
            ('Source,fr\n"unterminated,bonjour', ["fr"]),
            ("Source,fr\nHello,Bonjour,extra\n", ["fr"]),
        ):
            with self.subTest(csv_text=csv_text[:30]):
                with self.assertRaises(ValueError):
                    audit_roblox_localization_csv(csv_text, locales)

        with self.assertRaisesRegex(ValueError, "2 MiB"):
            audit_roblox_localization_csv("x" * (MAX_LOCALIZATION_CSV_BYTES + 1), ["fr"])
        many_rows = "Source,fr\n" + "Hello,Bonjour\n" * (MAX_LOCALIZATION_CSV_ROWS + 1)
        with self.assertRaisesRegex(ValueError, "10,000"):
            audit_roblox_localization_csv(many_rows, ["fr"])


class TestConnectionDiagnostics(unittest.TestCase):
    def test_registry_only_reports_versions_and_redacts_untrusted_fields(self):
        from mcp_core import MCP_SERVER_VERSION, diagnose_connection_helper, is_tool_call_read_only
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = True
        # Derive the version from the module under test instead of hardcoding it:
        # a release bump must not turn this into a false "older plugin" failure.
        client.health.return_value = {"ok": True, "version": MCP_SERVER_VERSION, "authMode": "scoped", "read_only": False, "queuePaused": True}
        client.peers.return_value = {"peers": [
            {"online": True, "dm": "edit", "pluginVersion": "4.1", "peerId": "secret-peer"},
            {"online": True, "dm": "server", "hasClient": True, "pluginVersion": "2.0"},
            {"online": True, "dm": "edit", "pluginVersion": "secret-token"},
            {"online": False, "dm": "server", "pluginVersion": "1.0"},
        ]}
        result = diagnose_connection_helper(client)
        self.assertTrue(is_tool_call_read_only("diagnose_connection", {}))
        self.assertTrue(is_tool_call_read_only("diagnose_connection", {"probeStudio": True}))
        self.assertEqual(result["status"], "connected")
        self.assertEqual(result["readAccess"], "authorized")
        self.assertTrue(result["bridge"]["inspectorMode"])
        self.assertEqual(result["peers"]["online"], 3)
        self.assertEqual(result["peers"]["stale"], 1)
        self.assertEqual(result["peers"]["clientAdvertised"], 1)
        self.assertEqual(result["pluginVersions"]["unknownOnline"], 1)
        codes = {check["code"] for check in result["checks"]}
        self.assertTrue({"older_plugin_reported", "unknown_plugin_version", "queue_paused"} <= codes)
        self.assertNotIn("secret", json.dumps(result))
        client.submit_job.assert_not_called()
        client.peers.return_value = {"peers": [{"online": True, "dm": "edit", "pluginVersion": MCP_SERVER_VERSION}]}
        self.assertNotIn("older_plugin_reported", [x["code"] for x in diagnose_connection_helper(client)["checks"]])
        client.health.return_value["authMode"] = "open"
        self.assertEqual(diagnose_connection_helper(client)["readAccess"], "open")
        client.peers.return_value = {"peers": [{"dm": "edit"}]}
        invalid = diagnose_connection_helper(client)
        self.assertEqual(invalid["status"], "bridge_error")
        self.assertEqual(invalid["peers"]["status"], "unknown")

    def test_diagnose_blames_rejected_plugin_polls_when_no_peer(self):
        """A plugin polling with a stale token never registers, so the
        registry is empty \u2014 diagnose must name the rejected polls (with
        the setup.py fix and the localhost rule), not just say open Studio."""
        from mcp_core import diagnose_connection_helper
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = False
        client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped",
                                      "read_only": False, "queuePaused": False,
                                      "pluginAuth": {"rejections": 7, "lastStatus": 401,
                                                     "lastPath": "/api/poll", "lastAt": 123.5}}
        client.peers.return_value = {"peers": [], "onlineCount": 0}
        result = diagnose_connection_helper(client)
        self.assertEqual(result["status"], "no_peer")
        self.assertEqual(result["pluginAuth"]["rejections"], 7)
        self.assertEqual(result["pluginAuth"]["lastStatus"], 401)
        self.assertEqual(result["pluginAuth"]["lastPath"], "/api/poll")
        entry = next(c for c in result["checks"] if c["code"] == "plugin_auth_rejected")
        self.assertEqual(entry["severity"], "error")
        self.assertIn("setup.py", entry["nextStep"])
        self.assertIn("localhost", entry["nextStep"])
        self.assertIn("cannot use wss://", entry["nextStep"])
        client.submit_job.assert_not_called()

    def test_diagnose_names_token_fingerprints_on_mismatch(self):
        """F1: with presented/expected fingerprints, diagnose names the
        wrong-folder install (and setup.py --fix); a matching fingerprint
        reads as a rotation race. Garbage fingerprints are dropped, never
        echoed into the report."""
        from mcp_core import diagnose_connection_helper

        def run_with(plugin_auth):
            client = mock.Mock()
            client.direct_dispatch = None
            client.read_only = False
            client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped",
                                          "read_only": False, "queuePaused": False,
                                          "pluginAuth": plugin_auth}
            client.peers.return_value = {"peers": [], "onlineCount": 0}
            return diagnose_connection_helper(client)

        base_auth = {"rejections": 3, "lastStatus": 401, "lastPath": "/api/poll", "lastAt": 1.0}
        mismatch = run_with({**base_auth, "lastPresentedFingerprint": "deadbeef",
                             "expectedFingerprint": "0123abcd"})
        self.assertEqual(mismatch["pluginAuth"]["fingerprintMatches"], False)
        entry = next(c for c in mismatch["checks"] if c["code"] == "plugin_auth_rejected")
        self.assertIn("deadbeef", entry["nextStep"])
        self.assertIn("0123abcd", entry["nextStep"])
        self.assertIn("--fix", entry["nextStep"])
        matching = run_with({**base_auth, "lastPresentedFingerprint": "0123abcd",
                             "expectedFingerprint": "0123abcd"})
        self.assertEqual(matching["pluginAuth"]["fingerprintMatches"], True)
        entry = next(c for c in matching["checks"] if c["code"] == "plugin_auth_rejected")
        self.assertIn("rotation race", entry["nextStep"])
        garbage = run_with({**base_auth, "lastPresentedFingerprint": "not-a-fingerprint!",
                            "expectedFingerprint": "0123abcd"})
        self.assertIsNone(garbage["pluginAuth"]["lastPresentedFingerprint"])
        self.assertIsNone(garbage["pluginAuth"]["fingerprintMatches"])
        self.assertNotIn("not-a-fingerprint", json.dumps(garbage))

    def test_setup_fix_unifies_sibling_checkout_tokens(self):
        """I3: fix_sibling_checkouts copies this folder's token into
        mismatching and token-less sibling checkouts and reports rows by
        fingerprint only -- no token value appears anywhere in the report."""
        from auth_core import token_fingerprint
        parent = Path(tempfile.mkdtemp(prefix="arena-i3-"))
        folders = {}
        for name, tok in (("checkout-a", "token-alpha-123"),
                          ("checkout-b", "token-bravo-456"), ("checkout-c", None)):
            folder = parent / name
            folder.mkdir(parents=True)
            (folder / "ArenaBridge.lua").write_text("-- stub", encoding="utf-8")
            (folder / "server.py").write_text("# stub", encoding="utf-8")
            if tok:
                (folder / "bridge.token").write_text(tok, encoding="utf-8")
            folders[name] = folder
        with mock.patch.object(bridge_setup, "HERE", folders["checkout-a"]):
            rows = bridge_setup.fix_sibling_checkouts("token-alpha-123")
        by_name = {Path(r["path"]).name: r for r in rows}
        self.assertIn("checkout-b", by_name)
        self.assertIn("checkout-c", by_name)
        self.assertEqual(by_name["checkout-b"]["action"], "bridge.token unified")
        self.assertEqual(by_name["checkout-c"]["action"], "bridge.token unified")
        self.assertEqual((folders["checkout-b"] / "bridge.token").read_text(encoding="utf-8"),
                         "token-alpha-123")
        self.assertEqual((folders["checkout-c"] / "bridge.token").read_text(encoding="utf-8"),
                         "token-alpha-123")
        self.assertEqual(by_name["checkout-b"]["fingerprint"], token_fingerprint("token-alpha-123"))
        self.assertNotIn("token-alpha-123", json.dumps(rows))
        self.assertNotIn("token-bravo-456", json.dumps(rows))

    def test_kit_deadline_checker_flags_january_2027_patterns(self):
        """I4: tools/check_kit_deadlines.py fails on GetProductInfoAsync
        ProductId reads, PlayerOwnsBundleAsync, and unreviewed GameId use;
        reviewed lines (-- deadline-ok) and .Id reads pass."""
        import subprocess
        script = Path(__file__).resolve().parent.parent / "tools" / "check_kit_deadlines.py"
        bad_dir = Path(tempfile.mkdtemp(prefix="arena-i4-"))
        (bad_dir / "Bad.luau").write_text(
            "local info = MarketplaceService:GetProductInfoAsync(1, Enum.InfoType.Asset)\n"
            "print(info.ProductId)\n"
            "local own = MarketplaceService:PlayerOwnsBundleAsync(player, 7)\n"
            "print(game.GameId)\n", encoding="utf-8")
        proc = subprocess.run([sys.executable, "-B", str(script), str(bad_dir)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("productid-field", proc.stdout)
        self.assertIn("owns-bundle", proc.stdout)
        self.assertIn("game-id", proc.stdout)
        (bad_dir / "Bad.luau").write_text(
            "local info = MarketplaceService:GetProductInfoAsync(1, Enum.InfoType.Asset)\n"
            "print(info.Id)\n"
            "print(game.GameId) -- deadline-ok: identity reporting only\n", encoding="utf-8")
        proc = subprocess.run([sys.executable, "-B", str(script), str(bad_dir)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_plugin_uses_localhost_name_not_ip_literal(self):
        """Studio 0.751+ (Dec 2026) refuses HttpService to literal private
        IPs before sending; the plugin must default to (and setup.py bake)
        the localhost NAME, and its poll loop must classify the refusal."""
        lua = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        self.assertIn('local BRIDGE_URL = "http://localhost:8077"', lua)
        self.assertNotIn('local BRIDGE_URL = "http://127.0.0.1', lua)
        self.assertIn("private/reserved", lua)
        self.assertIn("pollIpBlocked", lua)
        setup_src = (HERE / "setup.py").read_text(encoding="utf-8")
        self.assertIn('local BRIDGE_URL = "http://localhost:{port}"', setup_src)
        self.assertNotIn('local BRIDGE_URL = "http://127.0.0.1:{port}"', setup_src)

    def test_registry_only_mode_never_probes_or_reads_the_local_plugin(self):
        from mcp_core import diagnose_connection_helper
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = True
        client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped"}
        client.peers.return_value = {"peers": [{"online": True, "dm": "edit", "pluginVersion": "8.5.0"}]}
        with mock.patch.object(bridge_setup, "plugins_dir", side_effect=AssertionError("must stay opt-in")):
            result = diagnose_connection_helper(client)
        self.assertNotIn("studioProbe", result)
        self.assertNotIn("installedPlugin", result)
        client.submit_job.assert_not_called()

    def test_explicit_studio_ping_is_bounded_and_redacts_place_and_peer_data(self):
        from mcp_core import TOOL_MAP, validate_action_arguments, validate_arguments
        schema = TOOL_MAP["diagnose_connection"]["inputSchema"]
        self.assertEqual(validate_arguments(schema, {
            "probeStudio": True, "dm": "edit", "probeTimeoutSeconds": 3,
        }), "")
        self.assertIn("between 1 and 30", validate_action_arguments(
            "diagnose_connection", {"probeTimeoutSeconds": 31}))
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = True
        client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped"}
        client.peers.return_value = {"peers": [
            {"online": True, "dm": "edit", "pluginVersion": "8.5.0", "peerId": "private-peer-id"},
        ]}
        client.submit_job.return_value = {"status": "done", "result": {
            "place": "Private Place Name", "placeId": 123, "peerId": "private-peer-id",
            "pluginVersion": "8.5.0", "studio": "0.640.0.0", "dm": "edit",
        }}
        result = execute_tool(client, "diagnose_connection", {
            "probeStudio": True, "dm": "edit", "peerId": "private-peer-id",
            "probeTimeoutSeconds": 3,
        })
        client.submit_job.assert_called_once_with(
            "ping", {}, note="diagnose_connection:explicit_ping", wait=3.0,
            dm="edit", peer_id="private-peer-id")
        self.assertEqual(result["studioProbe"]["status"], "responded")
        self.assertEqual(result["studioProbe"]["dataModel"], "edit")
        self.assertEqual(result["studioProbe"]["pluginVersion"], "8.5.0")
        encoded = json.dumps(result)
        self.assertNotIn("Private Place Name", encoded)
        self.assertNotIn("private-peer-id", encoded)
        self.assertNotIn("placeId", encoded)
        client.submit_job.return_value = {"status": "done", "result": {
            "dm": ["edit"], "pluginVersion": {"unexpected": "object"}, "studio": [],
        }}
        untrusted_shapes = execute_tool(client, "diagnose_connection", {"probeStudio": True})
        self.assertEqual(untrusted_shapes["studioProbe"]["status"], "responded")
        self.assertIsNone(untrusted_shapes["studioProbe"]["dataModel"])
        self.assertIsNone(untrusted_shapes["studioProbe"]["pluginVersion"])
        client.submit_job.return_value = {"status": "error", "reason": ["bad"], "error": "ignored"}
        bad_reason = execute_tool(client, "diagnose_connection", {"probeStudio": True})
        self.assertEqual(bad_reason["studioProbe"]["status"], "probe_failed")

    def test_explicit_plugin_check_reads_only_a_version_and_redacts_file_contents(self):
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = False
        client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped"}
        client.peers.return_value = {"peers": []}
        with tempfile.TemporaryDirectory(prefix="arena-doctor-plugin-") as temp:
            plugin_file = Path(temp) / "ArenaBridge.lua"
            plugin_file.write_text(
                'local BRIDGE_TOKEN = "local-plugin-secret"\n'
                'local PLUGIN_VERSION = "6.1.0"\n', encoding="utf-8")
            with mock.patch.object(bridge_setup, "plugins_dir", return_value=temp):
                result = execute_tool(client, "diagnose_connection", {
                    "inspectInstalledPlugin": True,
                })
        self.assertEqual(result["installedPlugin"]["status"], "older_than_bundled")
        self.assertEqual(result["installedPlugin"]["version"], "6.1.0")
        encoded = json.dumps(result)
        self.assertNotIn("local-plugin-secret", encoded)
        self.assertNotIn(str(plugin_file), encoded)
        client.submit_job.assert_not_called()

    def test_explicit_probe_failure_is_sanitized(self):
        from mcp_core import diagnose_connection_helper
        client = mock.Mock()
        client.direct_dispatch = None
        client.read_only = False
        client.health.return_value = {"ok": True, "version": "8.5.0", "authMode": "scoped"}
        client.peers.return_value = {"peers": [{"online": True, "dm": "edit"}]}
        client.submit_job.return_value = {"status": "error", "reason": "peer_busy",
                                          "error": "private access token=do-not-return"}
        result = diagnose_connection_helper(client, probe_studio=True)
        self.assertEqual(result["studioProbe"]["status"], "peer_busy")
        self.assertNotIn("do-not-return", json.dumps(result))
        client.submit_job.side_effect = RuntimeError("private token=do-not-return-either")
        transport_error = diagnose_connection_helper(client, probe_studio=True)
        self.assertEqual(transport_error["studioProbe"]["status"], "bridge_error")
        self.assertNotIn("do-not-return-either", json.dumps(transport_error))

    def test_http_auth_offline_no_peer_and_cli_without_secrets(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        port = _free_port()
        httpd, state = create_http_server(host="127.0.0.1", port=port, token="correct-secret", state_dir=temp.name)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        def stop():
            state._reaper_stop.set()
            state.tunnel.stop()
            httpd.shutdown()
            httpd.server_close()
        self.addCleanup(stop)
        base = f"http://127.0.0.1:{port}"
        good = execute_tool(BridgeClient(base_url=base, token="correct-secret"), "diagnose_connection", {})
        self.assertEqual(good["status"], "no_peer")
        self.assertEqual(good["readAccess"], "authorized")
        wrong = execute_tool(BridgeClient(base_url=base, token="wrong-secret"), "diagnose_connection", {})
        self.assertEqual(wrong["status"], "auth_error")
        self.assertEqual(wrong["readAccess"], "denied")
        self.assertNotIn("wrong-secret", json.dumps(wrong))
        self.assertNotIn("correct-secret", json.dumps(good))
        env = dict(os.environ, BRIDGE_URL=base, BRIDGE_TOKEN="wrong-secret")
        result = subprocess.run([sys.executable, str(HERE / "arena_studio.py"), "doctor"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Overall: auth_error", result.stdout)
        self.assertIn("Bridge doctor", result.stdout)
        self.assertNotIn("wrong-secret", result.stdout + result.stderr)
        as_json = subprocess.run([sys.executable, str(HERE / "arena_studio.py"), "--json", "doctor"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(as_json.stdout)["status"], "auth_error")
        self.assertNotIn("wrong-secret", as_json.stdout + as_json.stderr)
        probe_env = dict(os.environ, BRIDGE_URL=base, BRIDGE_TOKEN="correct-secret")
        probe_cli = subprocess.run(
            [sys.executable, str(HERE / "arena_studio.py"), "--json", "doctor", "--probe-studio", "--dm", "edit"],
            env=probe_env, capture_output=True, text=True, timeout=10)
        self.assertEqual(probe_cli.returncode, 1)
        self.assertEqual(json.loads(probe_cli.stdout)["studioProbe"]["status"], "no_peer")
        self.assertNotIn("correct-secret", probe_cli.stdout + probe_cli.stderr)
        invalid_probe_timeout = subprocess.run(
            [sys.executable, str(HERE / "arena_studio.py"), "doctor", "--probe-studio",
             "--probe-timeout", "nan"], env=probe_env, capture_output=True, text=True, timeout=10)
        self.assertEqual(invalid_probe_timeout.returncode, 2)
        self.assertIn("between 1 and 30", invalid_probe_timeout.stderr)
        unreachable = execute_tool(BridgeClient(base_url=f"http://127.0.0.1:{_free_port()}", token="unique-private-token"), "diagnose_connection", {})
        self.assertEqual(unreachable["status"], "bridge_unreachable")
        self.assertNotIn("unique-private-token", json.dumps(unreachable))

    def test_error_details_are_not_echoed(self):
        from mcp_core import diagnose_connection_helper
        client = mock.Mock()
        client.health.side_effect = RuntimeError("secret-token https://bad.example/?token=secret-token")
        report = diagnose_connection_helper(client)
        self.assertEqual(report["status"], "bridge_error")
        self.assertNotIn("secret-token", json.dumps(report))
        client.peers.assert_not_called()


class TestV5OpsPlatform(unittest.TestCase):
    """v5: scoped tokens, rate limits, multi-agent bus, resilient jobs, audit chain, tunnel."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-v5-")
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.admin_token = "admin-secret-v5"
        self.httpd, self.state = create_http_server(
            host="127.0.0.1", port=self.port, token=self.admin_token, state_dir=self.tmp,
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.state._reaper_stop.set()
        self.state.tunnel.stop()
        self.httpd.shutdown()
        self.httpd.server_close()

    def _req(self, path, method="GET", body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw and raw.strip().startswith(("{", "[")) else raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)

    # -- tokens / scopes / rate limiting ------------------------------------

    def test_scoped_tokens_enforce_roles_and_rate_limits(self):
        created = self.state.tokens.create("reader", role="read", rate_limit=100, burst=100)
        reader = created["token"]
        self.assertTrue(created["note"])
        self.assertEqual(self._req("/api/state", token=reader)[0], 200)
        self.assertEqual(self._req("/api/jobs", method="POST", body={"type": "ping"}, token=reader)[0], 403)
        self.assertEqual(self._req("/api/tokens", token=reader)[0], 403)

        # Read scope cannot invoke a mutating MCP tool, even over /mcp.
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "write_script", "arguments": {"path": "ServerScriptService.X", "source": "print(1)"}}}
        status, body = self._req("/mcp", method="POST", body=rpc, token=reader)
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("insufficient_scope", json.dumps(body))

        # Admin can list, mint a write token, and revoke it.
        status, listing = self._req("/api/tokens", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(listing["count"], 2)
        writer = self.state.tokens.create("writer", role="write", rate_limit=50)
        status, jobs = self._req("/api/jobs", method="POST",
                                 body={"type": "ping", "wait": 0}, token=writer["token"])
        self.assertEqual(status, 201)
        status, revoked = self._req("/api/tokens", method="POST",
                                    body={"action": "revoke", "id": writer["id"]}, token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertTrue(revoked["revoked"])
        self.assertEqual(self._req("/api/jobs", method="POST", body={"type": "ping"}, token=writer["token"])[0], 401)

        # Unknown tokens are rejected everywhere except the public health probe.
        self.assertEqual(self._req("/api/state", token="nope")[0], 401)
        self.assertEqual(self._req("/api/health")[0], 200)

        # Rate limiting: one-request burst then 429 with Retry-After.
        slow = self.state.tokens.create("firehose", role="read", rate_limit=0.01, burst=1)
        self.assertEqual(self._req("/api/state", token=slow["token"])[0], 200)
        status, body = self._req("/api/state", token=slow["token"])
        self.assertEqual(status, 429)
        self.assertIn("rate limit", body["error"])
        self.assertGreaterEqual(body["retryAfter"], 1)

    def test_mixed_actions_respect_read_scope_across_mcp_and_rest(self):
        reader = self.state.tokens.create("reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("writer", role="write", rate_limit=100, burst=100)["token"]
        target = os.path.join(self.tmp, "should-not-write.png")
        for name, args in (("agent_bus", {"action": "post", "body": "denied"}),
                           ("agent_bus", {"action": "status", "agentId": "a", "status": "idle"}),
                           ("agent_bus", {"action": "export", "path": target}),
                           ("self_test", {}), ("require_fresh", {"path": "game.X"}),
                           ("render_offline", {"tree": {"name": "Workspace"}, "saveFile": target}),
                           ("audit_ui_layout", {"prefab": "hud_modern_shell", "deviceSweep": True})):
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            _, body = self._req("/mcp", method="POST", body=rpc, token=reader)
            self.assertEqual(body["result"]["structuredContent"]["reason"], "insufficient_scope", (name, body))
        self.assertFalse(os.path.exists(target))
        malformed = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "agent_bus", "arguments": ["bad"]}}
        code, reply = self._req("/mcp", method="POST", body=malformed, token=reader)
        self.assertEqual(code, 200)
        self.assertEqual(reply["error"]["code"], -32602)
        for route, method, body in (("/api/bus?action=register&name=reader", "GET", None),
                                    ("/api/bus?action=status&agentId=x&status=idle", "GET", None),
                                    ("/api/bus", "POST", {"action": "status", "agentId": "x", "status": "idle"}),
                                    ("/api/bus", "POST", {"action": "export", "path": target})):
            self.assertEqual(self._req(route, method=method, body=body, token=reader)[0], 403, route)
        self.assertEqual(self._req("/api/bus?action=stats", token=reader)[0], 200)
        rpc = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "agent_bus", "arguments": {"action": "register", "name": "writer"}}}
        _, body = self._req("/mcp", method="POST", body=rpc, token=writer)
        self.assertFalse(body["result"]["isError"])
        op_rpc = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bridge_ops", "arguments": {"action": "queue_pause"}}}
        _, op_body = self._req("/mcp", method="POST", body=op_rpc, token=writer)
        self.assertEqual(op_body["result"]["structuredContent"]["reason"], "insufficient_scope")
        self.assertFalse(self.state.queue_paused)
        with mock.patch("server.run_bridge_self_test", return_value={"ok": True}) as test_run:
            self.assertEqual(self._req("/api/self-test", token=reader)[0], 200)
            self.assertFalse(test_run.call_args.kwargs["include_studio_smoke"])
            self.assertEqual(self._req("/api/self-test", token=self.admin_token)[0], 200)
            self.assertTrue(test_run.call_args.kwargs["include_studio_smoke"])
            self.state.read_only = True
            try:
                self.assertEqual(self._req("/api/self-test", token=self.admin_token)[0], 200)
                self.assertFalse(test_run.call_args.kwargs["include_studio_smoke"])
                self.assertEqual(self._req("/api/bus", method="POST", body={"action": "register", "name": "admin"}, token=self.admin_token)[0], 403)
            finally:
                self.state.read_only = False

    def test_poll_requires_write_and_does_not_claim_with_read_token(self):
        reader = self.state.tokens.create("reader", role="read", rate_limit=100, burst=100)["token"]
        writer = self.state.tokens.create("plugin", role="write", rate_limit=100, burst=100)["token"]
        job, _ = self.state.enqueue_job("ping")
        code, _ = self._req("/api/poll?peerId=test-peer&dm=edit", token=reader)
        self.assertEqual(code, 403)
        self.assertEqual(self.state.jobs[job["id"]]["status"], "queued")
        self.assertNotIn("test-peer", self.state.peers)
        code, result = self._req("/api/poll?peerId=test-peer&dm=edit", token=writer)
        self.assertEqual(code, 200)
        self.assertEqual(result["job"]["id"], job["id"])

    def test_tasks_are_bound_to_authenticated_token_even_in_batches(self):
        a = self.state.tokens.create("same-label", role="read", rate_limit=100, burst=100)
        b = self.state.tokens.create("same-label", role="read", rate_limit=100, burst=100)
        request = {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "_meta": {"x-arena-principal": "spoof"},
                   "params": {"name": "search_tools", "arguments": {"query": "performance"}, "task": {}}}
        _, body = self._req("/mcp", method="POST", body=[request], token=a["token"])
        task_id = body[0]["result"]["taskId"]
        for method in ("tasks/get", "tasks/result", "tasks/update", "tasks/cancel"):
            call = {"jsonrpc": "2.0", "id": method, "method": method,
                    "_meta": {"x-arena-principal": "token:" + a["id"]},
                    "params": {"taskId": task_id, "timeoutMs": 10, "_meta": {"x-arena-principal": "token:" + a["id"]}}}
            _, denied = self._req("/mcp", method="POST", body=call, token=b["token"])
            self.assertEqual(denied["error"]["message"], "Unknown task", method)
        _, listed = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 2, "method": "tasks/list"}, token=b["token"])
        self.assertEqual(listed["result"]["tasks"], [])
        _, owner_list = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 3, "method": "tasks/list"}, token=a["token"])
        self.assertEqual(owner_list["result"]["tasks"][0]["taskId"], task_id)
        _, owner_get = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 4, "method": "tasks/get", "params": {"taskId": task_id}}, token=a["token"])
        self.assertEqual(owner_get["result"]["taskId"], task_id)

    def test_confirmation_identity_cannot_be_spoofed(self):
        from confirm_gate import ConfirmGate
        a = self.state.tokens.create("same-label", role="write", rate_limit=100, burst=100)
        b = self.state.tokens.create("same-label", role="write", rate_limit=100, burst=100)
        # Opted in deliberately: this test isolates *principal binding*, and the
        # default refusal of client answers would otherwise mask it (that policy
        # has its own test).
        gate = ConfirmGate(mode="write", trust_client_answers=True)
        previous = self.state.mcp_dispatcher.gate
        self.state.mcp_dispatcher.gate = gate
        self.addCleanup(setattr, self.state.mcp_dispatcher, "gate", previous)
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}, "x-arena-principal": "spoof"}
        params = {"name": "delete_instance", "arguments": {"paths": ["Workspace.Baseplate"]}}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "_meta": meta, "params": params}
        _, response = self._req("/mcp", method="POST", body=[request], token=a["token"])
        first = response[0]["result"]
        self.assertEqual(first["resultType"], "input_required")
        first_id = first["structuredContent"]["requestId"]
        self.assertEqual(gate.pending(first_id).principal, "token:" + a["id"])
        retry = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "_meta": dict(meta, **{"x-arena-principal": "token:" + a["id"]}),
                 "params": {**params, "requestState": first["requestState"], "inputResponses": {"confirm": {"action": "accept"}}}}
        _, rejected = self._req("/mcp", method="POST", body=retry, token=b["token"])
        self.assertEqual(rejected["result"]["structuredContent"]["reason"], "principal_mismatch")
        self.assertIsNotNone(gate.pending(first_id))
        self.assertEqual(len(self.state.jobs), 0)
        for pending in list(gate.status()["pending"]):
            gate.cancel(pending["requestId"])

    def test_read_scoped_camera_default_in_inspector(self):
        reader = self.state.tokens.create("camera-reader", role="read", rate_limit=100, burst=100)["token"]
        self.state.read_only = True
        self.state.mcp_client.read_only = True
        def submit(kind, payload, **kwargs):
            self.state.enqueue_job(kind, payload)
            return {"status": "done", "result": {"fov": 70}}
        with mock.patch.object(self.state.mcp_client, "submit_job", side_effect=submit) as jobs:
            def call(args):
                return self._req("/mcp", method="POST", token=reader, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "manage_camera", "arguments": args}})[1]
            self.assertFalse(call({})["result"]["isError"])
            self.assertEqual(jobs.call_args.args[1]["action"], "get")
            blocked = call({"action": "set", "fov": 80})
            self.assertTrue(blocked["result"]["isError"])
            self.assertEqual(blocked["result"]["structuredContent"]["reason"], "insufficient_scope")
            self.assertEqual(jobs.call_count, 1)

    def test_local_convenience_rejects_cross_origin_and_untrusted_host(self):
        job, _ = self.state.enqueue_job("ping")
        def request(path, headers):
            req = urllib.request.Request(self.base + path, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())
        cases = [{"Origin": "https://attacker.example"},
                 {"Origin": "null"},
                 {"Sec-Fetch-Site": "cross-site"},
                 {"Host": f"attacker.example:{self.port}"},
                 {"X-Forwarded-For": "203.0.113.7"}]
        for headers in cases:
            code, boot = request("/api/local-boot", headers)
            self.assertEqual(code, 200)
            self.assertFalse(boot["local"], headers)
            self.assertEqual(boot["token"], "")
            self.assertEqual(boot["bridgeDir"], "")
            for path in ("/api/agent-guide", "/api/jobs/" + job["id"]):
                self.assertEqual(request(path, headers)[0], 401, (headers, path))
        # v6.1.0 (P0-S2): being on loopback is no longer a credential. An
        # unauthenticated local request still boots (200, so the dashboard can
        # render its token banner) but gets no token; an admin one does.
        for headers in ({}, {"Origin": self.base, "Sec-Fetch-Site": "same-origin"}):
            code, boot = request("/api/local-boot", headers)
            self.assertEqual(code, 200)
            self.assertTrue(boot["local"])
            self.assertEqual(boot["token"], "")
            self.assertTrue(boot["tokenWithheld"])
            # Read-only discovery endpoints keep the loopback convenience (they
            # carry no credential); the credential itself is what stopped being
            # handed out.
            self.assertEqual(request("/api/agent-guide", headers)[0], 200)
            authed = dict(headers, **{"X-Arena-Token": self.admin_token})
            self.assertEqual(request("/api/local-boot", authed)[1]["token"], self.admin_token)
            self.assertEqual(request("/api/agent-guide", authed)[0], 200)

    def test_kit_assets_cannot_escape_to_sibling_prefix_directory(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp, mock.patch("image_pipeline.find_kit_root", return_value=Path(tmp)):
            root = Path(tmp) / "assets"
            for folder in ("images", "audio", "images-secret", "audio-secret"):
                (root / folder).mkdir(parents=True)
            (root / "images" / "ok.png").write_bytes(b"image")
            (root / "audio" / "ok.wav").write_bytes(b"audio")
            (root / "images-secret" / "secret.png").write_bytes(b"private")
            (root / "audio-secret" / "secret.wav").write_bytes(b"private")
            (root / "images" / "link.png").symlink_to(root / "images-secret" / "secret.png")
            (root / "audio" / "link.wav").symlink_to(root / "audio-secret" / "secret.wav")
            for kind, good, bad in (("image", "ok.png", "../images-secret/secret.png"),
                                     ("audio", "ok.wav", "../audio-secret/secret.wav")):
                self.assertEqual(self._req(f"/api/kit/{kind}/{good}")[0], 200)
                self.assertEqual(self._req(f"/api/kit/{kind}/{bad}")[0], 404)
                link = "link.png" if kind == "image" else "link.wav"
                self.assertEqual(self._req(f"/api/kit/{kind}/{link}")[0], 404)

    def test_read_scoped_luau_check_never_falls_back_to_studio(self):
        reader = self.state.tokens.create("source-reader", role="read", rate_limit=100, burst=100)["token"]
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "luau_check", "arguments": {"code": "return 1"}}}
        with mock.patch("mcp_core._find_tool_binary", return_value=None), mock.patch.object(self.state.mcp_client, "submit_job") as jobs:
            code, response = self._req("/mcp", method="POST", token=reader, body=request)
            self.assertEqual(code, 200)
            result = response["result"]["structuredContent"]
            self.assertFalse(result["toolchainAvailable"])
            self.assertFalse(result["ok"])
            jobs.assert_not_called()
        self.assertEqual(len(self.state.jobs), 0)

    def test_read_scoped_onboarding_audit_without_studio(self):
        reader = self.state.tokens.create("plan-reader", role="read", rate_limit=100, burst=100)["token"]
        args = {"milestones": [{"id": "start", "prerequisites": ["missing"]}]}
        code, response = self._req("/mcp", method="POST", token=reader, body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "audit_onboarding_plan", "arguments": args}})
        self.assertEqual(code, 200)
        self.assertFalse(response["result"]["isError"])
        result = response["result"]["structuredContent"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["totalIssues"], 4)
        self.assertEqual(len(self.state.jobs), 0)

    # -- multi-agent bus ----------------------------------------------------

    def test_agent_bus_presence_mailbox_leases_and_handoff(self):
        res = self._req("/api/bus", method="POST", token=self.admin_token, body={
            "action": "register", "name": "Gemini 4 Argon", "role": "partner",
            "capabilities": ["roblox", "qa"],
        })
        self.assertEqual(res[0], 200)
        gem = res[1]
        claude = self.state.bus.handle({"action": "register", "name": "Claude", "role": "builder"})
        self.assertEqual(self.state.bus.stats()["agents"], 2)

        self.state.bus.handle({"action": "post", "agentId": gem["id"], "to": claude["id"],
                               "subject": "handoff", "body": "take the UI pass", "kind": "handoff"})
        self.state.bus.handle({"action": "post", "agentId": gem["id"], "subject": "broadcast",
                               "body": "standup in 5"})
        inbox = self.state.bus.handle({"action": "inbox", "agentId": claude["id"]})
        self.assertEqual(inbox["count"], 2)
        self.assertEqual(inbox["unread"], 2)
        self.state.bus.handle({"action": "mark_read", "agentId": claude["id"], "all": True})
        self.assertEqual(self.state.bus.handle({"action": "inbox", "agentId": claude["id"]})["unread"], 0)

        task = self.state.bus.handle({"action": "task_create", "title": "Polish shop UI",
                                      "createdBy": gem["id"], "priority": "critical", "tags": ["ui"]})
        # Claim with a one-second lease; a second agent must be refused while it holds.
        self.state.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": gem["id"], "leaseSeconds": 1})
        with self.assertRaises(ValueError):
            self.state.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": claude["id"]})
        # ...and allowed once the lease expires, without any manual cleanup.
        time.sleep(1.2)
        taken = self.state.bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": claude["id"]})
        self.assertEqual(taken["assignee"], claude["id"])
        self.assertEqual(taken["leaseExpiries"], 1)

        done = self.state.bus.handle({"action": "task_complete", "taskId": task["id"], "agentId": claude["id"],
                                      "result": "UI shipped", "artifacts": ["StarterGui/Shop"]})
        self.assertEqual(done["status"], "done")
        handoff = self.state.bus.handle({"action": "export", "path": os.path.join(self.tmp, "HANDOFF.md")})
        self.assertIn("# Agent handoff brief", handoff["markdown"])
        self.assertIn("Polish shop UI", handoff["markdown"])
        self.assertTrue(os.path.isfile(handoff["path"]))

    # -- resilient job queue ------------------------------------------------

    def test_job_idempotency_priority_retry_and_reaping(self):
        state = self.state
        job1, _ = state.enqueue_job("ping", note="first", idempotency_key="abc123")
        job2, _ = state.enqueue_job("ping", note="dedupe", idempotency_key="abc123")
        self.assertEqual(job1["id"], job2["id"])
        self.assertEqual(state.jobs[job1["id"]]["deduplicated"], 1)
        self.assertEqual(len([j for j in state.jobs.values() if j["status"] == "queued"]), 1)

        low, _ = state.enqueue_job("ping", note="low", priority=7)
        high, _ = state.enqueue_job("ping", note="high", priority=0)
        peer = state.record_poll({"peer": ["peer-priority"], "dm": ["edit"], "place": ["p"], "placeId": ["1"]})
        first = state.poll_for_job(peer, wait_seconds=0.1)
        self.assertEqual(first["id"], high["id"])
        second = state.poll_for_job(peer, wait_seconds=0.1)
        self.assertEqual(second["id"], job1["id"])  # priority 5 beats priority 7
        third = state.poll_for_job(peer, wait_seconds=0.1)
        self.assertEqual(third["id"], low["id"])

        # Transient failure is retried once, then fails permanently.
        retry_job, evt = state.enqueue_job("ping", note="retry", max_retries=1)
        state.poll_for_job(peer, wait_seconds=0.1)
        state.complete_job({"id": retry_job["id"], "ok": False, "error": "peer disconnected mid-job",
                            "peerId": "peer-priority"})
        self.assertEqual(state.jobs[retry_job["id"]]["status"], "queued")
        self.assertFalse(evt.is_set())
        state.poll_for_job(peer, wait_seconds=0.1)
        state.complete_job({"id": retry_job["id"], "ok": False, "error": "peer disconnected again",
                            "peerId": "peer-priority"})
        self.assertEqual(state.jobs[retry_job["id"]]["status"], "error")
        self.assertTrue(evt.is_set())
        self.assertEqual(state.jobs[retry_job["id"]]["retries"], 1)

        # A job claimed by a peer that vanishes is requeued by the reaper.
        orphan, _ = state.enqueue_job("ping", note="orphan")
        state.poll_for_job(peer, wait_seconds=0.1)
        with state.lock:
            state.jobs[orphan["id"]]["claimed"] = time.time() - 60
            for pid in list(state.peers):
                state.peers[pid]["lastPoll"] = 0
        result = state.reap_jobs()
        self.assertGreaterEqual(result["recovered"], 1)
        self.assertEqual(state.jobs[orphan["id"]]["status"], "queued")

        # Timeout reaping finalises a stuck running job.
        state.clear_queue()
        stuck, stuck_evt = state.enqueue_job("ping", note="stuck", timeout=1)
        peer2 = state.record_poll({"peer": ["peer-stuck"], "dm": ["edit"], "place": ["p"], "placeId": ["1"]})
        state.poll_for_job(peer2, wait_seconds=0.1)
        with state.lock:
            state.jobs[stuck["id"]]["claimed"] = time.time() - 30
        state.reap_jobs()
        self.assertEqual(state.jobs[stuck["id"]]["status"], "error")
        self.assertIn("timeout", state.jobs[stuck["id"]]["error"])
        self.assertTrue(stuck_evt.is_set())

    def test_a_peer_crash_loop_is_capped_counted_and_audited(self):
        """P1-B1: a payload that reliably kills the peer was requeued forever.

        The orphan path incremented `attempts` and never compared it with
        anything, so a `run_luau` that hard-crashed the place came back on every
        sweep, each time consuming another peer, and every requeue looked like
        progress in the queue view. The cap is `max(2, maxRetries + 2)` claims.
        """
        state = self.state
        state.clear_queue()
        job, evt = state.enqueue_job("run_luau", payload={"code": "while true do end"},
                                     note="crashy", max_retries=1)
        peer = state.record_poll({"peer": ["peer-crashy"], "dm": ["edit"], "place": ["p"],
                                  "placeId": ["1"]})
        cap = 3  # maxRetries(1) + 2
        claims = 0
        requeues = 0
        result = {}
        for _ in range(8):
            # The peer comes back, takes the job, and dies: re-register it (which
            # is what a reconnecting Studio does), claim, age the claim past the
            # orphan threshold, then drop it offline and let the reaper look.
            peer = state.record_poll({"peer": ["peer-crashy"], "dm": ["edit"], "place": ["p"],
                                      "placeId": ["1"]})
            claimed = state.poll_for_job(peer, wait_seconds=0.05)
            if not claimed:
                break
            self.assertEqual(claimed["id"], job["id"])
            claims += 1
            with state.lock:
                state.jobs[job["id"]]["claimed"] = time.time() - 60
                for pid in list(state.peers):
                    state.peers[pid]["lastPoll"] = 0
            result = state.reap_jobs()
            if state.jobs[job["id"]]["status"] == "error":
                break
            requeues += result.get("recovered", 0)

        final = state.jobs[job["id"]]
        self.assertEqual(final["status"], "error", f"the crash loop was not capped: {final}")
        self.assertIn("peer_crash_loop", final["error"])
        self.assertIn(str(cap), final["error"], "the message must say what the cap was")
        self.assertFalse(final["ok"])
        self.assertEqual(claims, cap, f"expected exactly {cap} peer claims, saw {claims}")
        self.assertEqual(final["attempts"], cap, "`attempts` must count claims, nothing else")
        self.assertEqual(final["requeues"], cap - 1, "one fewer recovery than claims")
        self.assertTrue(evt.is_set(), "a waiter must be woken when the job fails")
        self.assertEqual(result.get("crashLoops"), 1, result)
        self.assertIn("job.crash_loop",
                      [e["action"] for e in state.telemetry.audit.tail(60)["entries"]])
        kinds = [e["kind"] for e in state.telemetry.events.since(0, 200).get("events") or []]
        self.assertIn("job.crash_loop", kinds)

        # A job with no retries configured still gets the floor of 2 claims, so a
        # single flaky peer does not fail work that could have succeeded.
        state.clear_queue()
        plain, _ = state.enqueue_job("ping", note="no-retries")
        for expected_status in ("queued", "error"):
            peer = state.record_poll({"peer": ["peer-crashy"], "dm": ["edit"], "place": ["p"],
                                      "placeId": ["1"]})
            self.assertIsNotNone(state.poll_for_job(peer, wait_seconds=0.05),
                                 "the floor of 2 claims was not offered")
            with state.lock:
                state.jobs[plain["id"]]["claimed"] = time.time() - 60
                for pid in list(state.peers):
                    state.peers[pid]["lastPoll"] = 0
            state.reap_jobs()
            self.assertEqual(state.jobs[plain["id"]]["status"], expected_status)
        self.assertEqual(state.jobs[plain["id"]]["attempts"], 2)
        self.assertIn("peer_crash_loop", state.jobs[plain["id"]]["error"])
        state.clear_queue()

    def test_fleet_state_survives_a_corrupt_file_and_a_crash_mid_write(self):
        """P1-B4: `_save_fleet` used `write_text` on the live path, so a crash
        mid-write left a truncated `fleet.json` that `_load_fleet` swallowed with
        `except (OSError, ValueError): return` — pins and labels silently reset,
        no diagnostic anywhere, and the next save overwrote the evidence."""
        with tempfile.TemporaryDirectory(prefix="arena-v61-fleet-") as tmp:
            state_dir = Path(tmp)

            def state_with(**kw):
                st = bridge_server.BridgeState(token="fleet-token", state_dir=state_dir, **kw)
                self.addCleanup(st._reaper_stop.set)
                return st

            good = state_with()
            good.studio_pin = "peer-A"
            good.peer_labels = {"peer-A": "main place"}
            good._save_fleet()
            self.assertEqual(json.loads((state_dir / "fleet.json").read_text(encoding="utf-8")),
                             {"pinned": "peer-A", "labels": {"peer-A": "main place"}})

            reloaded = state_with()
            self.assertEqual(reloaded.studio_pin, "peer-A")
            self.assertEqual(reloaded.peer_labels, {"peer-A": "main place"})
            self.assertIsNone(reloaded.fleet_load_warning)
            self.assertIsNone(reloaded.fleet_snapshot()["fleetLoadWarning"])

            # Exactly what a crash mid-write leaves behind.
            truncated = '{"pinned": "peer-A", "lab'
            (state_dir / "fleet.json").write_text(truncated, encoding="utf-8")
            broken = state_with()
            self.assertIsNone(broken.studio_pin, "defaults are used")
            self.assertEqual(broken.peer_labels, {})
            self.assertIn("unreadable", broken.fleet_load_warning or "")
            self.assertIn("fleet.json", broken.fleet_snapshot()["fleetLoadWarning"] or "")
            kept = sorted(state_dir.glob("fleet.json.corrupt-*"))
            self.assertEqual(len(kept), 1, "the corrupt bytes must be kept, not overwritten")
            self.assertEqual(kept[0].read_text(encoding="utf-8"), truncated)
            self.assertFalse((state_dir / "fleet.json").exists(),
                             "the unreadable file is moved aside, so the next save starts clean")
            kinds = [e["kind"] for e in broken.telemetry.events.since(0, 200).get("events") or []]
            self.assertIn("fleet.load_failed", kinds)

            # A non-object payload is refused too, rather than half-applied.
            (state_dir / "fleet.json").write_text("[1, 2, 3]", encoding="utf-8")
            wrong_shape = state_with()
            self.assertIn("expected a JSON object", wrong_shape.fleet_load_warning or "")
            self.assertIsNone(wrong_shape.studio_pin)

            # And the atomic write itself: a stale temp file from an interrupted
            # save is never mistaken for the live one, and a successful save
            # leaves no temp file behind.
            (state_dir / "fleet.json").unlink(missing_ok=True)  # already quarantined above
            (state_dir / "fleet.json.tmp").write_text("{ partial", encoding="utf-8")
            after = state_with()
            self.assertIsNone(after.fleet_load_warning, "a stale .tmp is not the live file")
            after.studio_pin = "peer-B"
            after._save_fleet()
            self.assertEqual(json.loads((state_dir / "fleet.json").read_text(encoding="utf-8"))["pinned"],
                             "peer-B")
            self.assertFalse((state_dir / "fleet.json.tmp").exists(),
                             "os.replace consumed the temp file")

    # -- observability ------------------------------------------------------

    def test_metrics_events_and_tamper_evident_audit(self):
        self.state.enqueue_job("ping", note="metrics")
        self.state.telemetry.metrics.observe("unit_latency_ms", 12.5, {"route": "/api/jobs"})
        self.state.telemetry.metrics.observe("unit_latency_ms", 30.0, {"route": "/api/jobs"})
        self.state.telemetry.events.emit("unit.event", {"hello": "world"})

        self.state.tokens.create("audited", role="read")
        status, metrics = self._req("/api/metrics", token=self.admin_token)
        self.assertEqual(status, 200)
        names = {c["name"] for c in metrics["counters"]}
        self.assertIn("bridge_jobs_enqueued_total", names)
        hist = next(h for h in metrics["histograms"] if h["name"] == "unit_latency_ms")
        self.assertEqual(hist["count"], 2)
        self.assertGreaterEqual(hist["p95"], hist["p50"])

        status, text = self._req("/api/metrics?format=prometheus", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertIn("# TYPE bridge_jobs_enqueued_total counter", text)
        self.assertIn('unit_latency_ms_count{route="/api/jobs"} 2', text)

        status, events = self._req("/api/events?once=1&since=0&limit=20", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertTrue(any(e["kind"] == "unit.event" for e in events["events"]))

        status, verify = self._req("/api/audit?verify=1", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertTrue(verify["ok"])
        self.assertGreater(verify["entries"], 0)

        # Tamper with an entry in memory: the chain verification must notice.
        with self.state.telemetry.audit.lock:
            victim = self.state.telemetry.audit.entries[-1]
            victim["actor"] = "someone-else"
        broken = self.state.telemetry.audit.verify()
        self.assertFalse(broken["ok"])
        self.assertIn("hash", broken["reason"])

    def test_tunnel_refuses_to_publish_an_unauthenticated_bridge(self):
        open_state = BridgeState(token="", read_only=False, state_dir=tempfile.mkdtemp(prefix="arena-open-"))
        blocked = open_state.tunnel_action({"action": "start"})
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("without a token", blocked["lastError"])
        # Status checks are always allowed.
        self.assertIn(open_state.tunnel_action({"action": "status"})["state"], ("stopped", "unavailable"))
        # With a token configured the guard steps aside (the sandbox has no binary,
        # so the supervisor reports unavailable rather than blocked).
        allowed = self.state.tunnel_action({"action": "start"})
        self.assertNotEqual(allowed["state"], "blocked")

    def test_inspector_rest_blocks_snapshot_and_fleet_writes(self):
        with mock.patch.object(self.state, "_persist_snapshot"):
            saved = self.state.handle_snapshots({"action": "save", "label": "existing", "scripts": []})
        count = len(self.state.snapshots)
        self.state.read_only = True
        for action in ({"action": "save", "label": "blocked", "scripts": []},):
            code, _ = self._req("/api/snapshots", method="POST", token=self.admin_token, body=action)
            self.assertEqual(code, 403)
        self.assertEqual(len(self.state.snapshots), count)
        self.assertEqual(self._req("/api/snapshots", token=self.admin_token)[1]["count"], count)
        self.assertEqual(self._req("/api/snapshots/" + saved["id"], token=self.admin_token)[0], 200)
        for action in ({"action": "label", "peerId": "any", "label": "blocked"},
                       {"action": "clear_active"}, {"action": "set_active", "peerId": "any"}):
            code, _ = self._req("/api/studios", method="POST", token=self.admin_token, body=action)
            self.assertEqual(code, 403)
        self.assertEqual(self.state.peer_labels, {})
        self.assertIsNone(self.state.studio_pin)
        self.assertEqual(self._req("/api/studios", token=self.admin_token)[0], 200)
        with self.assertRaises(PermissionError):
            self.state.handle_snapshots({"action": "save"})
        with self.assertRaises(PermissionError):
            self.state.fleet_action({"action": "clear_active"})

    def test_inspector_jobs_fail_closed_on_unclassified_and_new_writes(self):
        self.state.read_only = True
        before = len(self.state.jobs)
        denied = [("batch_write", {"files": [{"parent": "ServerStorage", "name": "A", "source": "return 1"}]}),
                  ("scatter_props", {"sourcePath": "Workspace.Part", "points": [[0, 0, 0, 0]]}),
                  ("future_job", {}), ("require_fresh", {"path": "game.X"}),
                  ("camera", {"action": "set"}), ("find_replace_scripts", {"dryRun": False})]
        for kind, payload in denied:
            code, body = self._req("/api/jobs", method="POST", token=self.admin_token,
                                   body={"type": kind, "payload": payload})
            self.assertEqual(code, 403, (kind, body))
        self.assertEqual(len(self.state.jobs), before)
        allowed = [("ping", {}), ("mesh_capabilities", {}), ("camera", {"action": "get"}),
                   ("terrain", {"action": "materials"}), ("find_replace_scripts", {"dryRun": True}),
                   ("device_simulator", {"action": "status"})]
        for kind, payload in allowed:
            code, body = self._req("/api/jobs", method="POST", token=self.admin_token,
                                   body={"type": kind, "payload": payload})
            self.assertEqual(code, 201, (kind, body))
        self.assertEqual(len(self.state.jobs), before + len(allowed))
        self.state.read_only = False
        code, _ = self._req("/api/jobs", method="POST", token=self.admin_token,
                            body={"type": "future_job", "payload": {}})
        self.assertEqual(code, 201)  # Non-Inspector extensions keep their previous behavior.

    def test_read_only_bridge_blocks_playtest_mutations_and_keeps_reads(self):
        ro = BridgeState(token="t", read_only=True, state_dir=tempfile.mkdtemp(prefix="arena-ro-"))
        # Synthetic input drives the live game and the native test runner writes a
        # temporary Script, so both are mutations; so is applying a device profile.
        for kind, payload in (
            ("virtual_input", {"steps": [{"action": "press", "key": "E"}]}),
            ("studio_tests", {"mode": "run"}),
            ("device_simulator", {"action": "set_device", "deviceId": "iPhone15Pro"}),
        ):
            with self.assertRaises(PermissionError) as caught:
                ro.enqueue_job(kind, payload)
            self.assertIn("--read-only", str(caught.exception))
        # Reading the simulated device is what an Inspector-only bridge is for.
        job, _evt = ro.enqueue_job("device_simulator", {"action": "status"})
        self.assertEqual(job["type"], "device_simulator")
        self.assertEqual(len(ro.pending), 1)
        self.assertEqual(len(ro.MUTATING_JOB_TYPES & {"virtual_input", "studio_tests"}), 2)

    def test_ops_report_and_public_health_shape(self):
        status, health = self._req("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["version"], "8.6.5")
        self.assertIn("tunnel", health)
        self.assertIn("agents", health)
        status, ops = self._req("/api/ops", token=self.admin_token)
        self.assertEqual(status, 200)
        for key in ("health", "tunnel", "bus", "audit", "recentJobs", "openTasks"):
            self.assertIn(key, ops)

    # -- v5.1 partner tasks: sweeper, incremental handoff, prompts, tunnel token --

    def test_stale_agent_sweeper_and_incremental_handoff(self):
        bus = self.state.bus
        builder = bus.handle({"action": "register", "name": "Builder", "role": "builder"})
        partner = bus.handle({"action": "register", "name": "Partner", "role": "qa"})
        live_task = bus.handle({"action": "task_create", "title": "Held by a live agent",
                                "createdBy": builder["id"], "priority": "high"})
        dead_task = bus.handle({"action": "task_create", "title": "Held by a dead agent",
                                "createdBy": builder["id"], "detail": "should be released"})
        bus.handle({"action": "task_claim", "taskId": live_task["id"], "agentId": builder["id"]})
        bus.handle({"action": "task_claim", "taskId": dead_task["id"], "agentId": partner["id"]})

        # Partner stops heart-beating a long time ago; builder is still alive.
        bus.agents[partner["id"]]["lastSeen"] = time.time() - 5000
        swept = bus.handle({"action": "sweep", "offlineSeconds": 900})
        self.assertEqual(swept["tasksReaped"], 1)
        self.assertEqual(swept["released"][0]["taskId"], dead_task["id"])
        self.assertEqual(bus.tasks[dead_task["id"]]["status"], "todo")
        self.assertIsNone(bus.tasks[dead_task["id"]]["assignee"])
        self.assertIsNone(bus.tasks[dead_task["id"]]["lease"])
        self.assertEqual(bus.tasks[live_task["id"]]["status"], "in_progress")

        # Idempotent: a second sweep releases nothing and posts no second alert.
        again = bus.handle({"action": "sweep", "offlineSeconds": 900})
        self.assertEqual(again["tasksReaped"], 0)
        self.assertFalse(again["alerted"])
        alerts = [m for m in bus.messages if m["kind"] == "alert"]
        self.assertEqual(len(alerts), 1)
        self.assertIn("Stale agent tasks released", alerts[0]["subject"])

        stats = bus.stats()
        self.assertEqual(stats["tasksReaped"], 1)
        self.assertEqual(stats["agentsReaped"], 1)
        self.assertIsNotNone(stats["lastSweepAt"])
        # Counters survive a reload (persisted with the board).
        reloaded = AgentBus(bus.path)
        self.assertEqual(reloaded.stats()["tasksReaped"], 1)

        # Export: cursor filtering keeps old activity out, open tasks stay in.
        bus.handle({"action": "post", "agentId": builder["id"], "body": "BEFORE-MARKER", "subject": "old"})
        cursor = bus.stats()["cursor"]
        bus.handle({"action": "post", "agentId": builder["id"], "body": "AFTER-MARKER", "subject": "new"})
        fresh = bus.handle({"action": "export", "since": cursor})
        self.assertIn("AFTER-MARKER", fresh["markdown"])
        self.assertNotIn("BEFORE-MARKER", fresh["markdown"])
        self.assertIn("Held by a live agent", fresh["markdown"])

        summary = bus.handle({"action": "export", "summaryOnly": True})
        self.assertIn("Held by a live agent", summary["markdown"])
        self.assertNotIn("should be released", summary["markdown"])  # detail omitted
        self.assertIn("_No messages._", summary["markdown"])
        self.assertLess(len(summary["markdown"]), len(bus.handle({"action": "export"})["markdown"]))

    def test_mcp_prompts_render_live_bus_state(self):
        from mcp_core import PROMPTS, get_mcp_prompt
        names = [p["name"] for p in PROMPTS]
        # No literal count: `tools/emit_facts.py --check` owns the number in prose, and
        # TestV61M3Prompts owns the invariant that every advertised prompt renders.
        for name in ("multi_agent_handoff", "bus_standup", "task_triage"):
            self.assertIn(name, names)

        self.state.bus.handle({"action": "register", "name": "Roster Probe", "role": "qa"})
        self.state.bus.handle({"action": "task_create", "title": "Probe task", "priority": "critical"})
        for name in ("multi_agent_handoff", "bus_standup", "task_triage"):
            prompt = get_mcp_prompt(name, {}, self.state.mcp_client)
            text = prompt["messages"][0]["content"]["text"]
            self.assertIn("Roster Probe", text, name)
            self.assertIn("Probe task", text, name)
            self.assertTrue(prompt["description"])

        # No client (or a dead bridge) must degrade to the safe fallback, never raise.
        offline = get_mcp_prompt("bus_standup", {}, None)
        self.assertIn("unavailable", offline["messages"][0]["content"]["text"])

        # The dispatcher wires the client through prompts/get.
        resp = self.state.mcp_dispatcher.handle_payload(
            {"jsonrpc": "2.0", "id": 9, "method": "prompts/get",
             "params": {"name": "task_triage", "arguments": {}}})
        self.assertIn("Roster Probe", resp["result"]["messages"][0]["content"]["text"])

    def test_named_tunnel_token_is_validated_before_spawn(self):
        from tunnel_manager import TunnelManager, validate_named_token
        good = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="
        self.assertTrue(validate_named_token(good)[0])
        for bad, needle in (("", "empty"), ("   ", "empty"), ("short", "too short"),
                            ("has space", "whitespace"), ("https://x.trycloudflare.com", "URL"),
                            ("bad$chars$here$and$long$enough", "unexpected")):
            ok, reason = validate_named_token(bad)
            self.assertFalse(ok, bad)
            self.assertIn(needle.lower(), reason.lower(), bad)

        bad_mgr = TunnelManager(port=self.port, flavor="cloudflared", named_token="bad token here",
                                state_dir=self.tmp)
        started = bad_mgr.start()
        self.assertEqual(started["state"], "error")
        self.assertIn("token", started["lastError"].lower())
        self.assertFalse(started["namedTokenValid"])
        bad_mgr.binary = "/bin/true"  # even with a binary present, the token never reaches a subprocess
        bad_mgr.flavor = "cloudflared"
        with self.assertRaises(RuntimeError):
            bad_mgr._command()

        named = TunnelManager(port=self.port, flavor="cloudflared", named_token=good, state_dir=self.tmp,
                              name="studio.example.com")
        named.binary, named.flavor = "/bin/true", "cloudflared"
        cmd = named._command()
        # Runs before `run --token`: the child's own metrics server (structured
        # /ready + /quicktunnel) and a short graceful-shutdown window instead of
        # cloudflared's 30 s default.
        metrics_at = cmd.index("--metrics")
        self.assertTrue(cmd[metrics_at + 1].startswith("127.0.0.1:"))
        self.assertEqual(cmd[cmd.index("--grace-period") + 1], "5s")
        without_metrics = [a for i, a in enumerate(cmd) if i not in (metrics_at, metrics_at + 1)]
        self.assertEqual(
            without_metrics,
            ["/bin/true", "tunnel", "--no-autoupdate", "--grace-period", "5s", "run", "--token", good],
        )
        self.assertLess(metrics_at, cmd.index("run"))
        self.assertNotIn("--url", cmd)
        shown = named.status()
        self.assertTrue(shown["namedTokenValid"])
        self.assertEqual(shown["name"], "studio.example.com")

    def test_dashboard_ops_tab_is_responsive_and_eventsource_reconnects(self):
        # v6.1.0 (P4-D1): the page is a shell that references /static/; the
        # behaviour lives in dashboard.css and dashboard.js.
        html = bridge_server.dashboard_html()
        self.assertIn('<link rel="stylesheet" href="/static/dashboard.css?v=', html)
        self.assertIn('<script src="/static/dashboard.js?v=', html)
        self.assertNotIn("__BRIDGE_VERSION__", html)
        # No inline script or handler can survive a `script-src 'self'` CSP, so
        # none may be emitted: this is what keeps P0-S3 from regressing.
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(html, r"\son[a-z]+\s*=")

        bundle = dashboard_bundle()
        for needle in ("copyMcpConfig", "Copy config: HTTP tunnel", "@media(max-width:720px)",
                       "grid-template-columns:repeat(2,minmax(0,1fr))",
                       "Reconnecting (${Math.round(wait/1000)}s)", "EV_DELAY * 2",
                       "overflow-x:hidden"):
            self.assertIn(needle, bundle, needle)

        node = shutil.which("node")
        if node:
            path = os.path.join(self.tmp, "dashboard.js")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(dashboard_source("dashboard.js"))
            checked = subprocess.run([node, "--check", path], capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_latency_script_measures_percentiles_and_reports_auth_errors(self):
        import http.server
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = os.path.join(repo, "jobs", "measure_tunnel_latency.py")

        class FakeBridge(http.server.BaseHTTPRequestHandler):
            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                # The peer pre-flight: an authoritative "one peer here", so the script
                # measures instead of reporting that there is nothing to time.
                if self.path.split("?")[0] == "/api/peers":
                    self._send(200, json.dumps({"peers": [{"peerId": "fake", "online": True}]}).encode())
                else:
                    self._send(404, b'{"error":"not found"}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                if self.headers.get("Authorization") != "Bearer good-token":
                    self._send(401, b'{"error":"unauthorized"}')
                    return
                time.sleep(0.005)
                if self.path.split("?")[0] == "/mcp":
                    tool = (json.loads(raw).get("params") or {}).get("name")
                    self._send(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                        "content": [{"type": "text", "text": f"{tool}: ok"}],
                        "isError": False,
                        "structuredContent": {"ok": True}}}).encode())
                else:
                    self._send(200, json.dumps({"id": "job-1", "status": "done", "result": {"ok": True}}).encode())

            def log_message(self, *args):
                pass

        fake = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBridge)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{fake.server_address[1]}"
        try:
            ok = subprocess.run([sys.executable, script, "--url", f"local={base}", "--token", "good-token",
                                 "--runs", "3", "--markdown"], capture_output=True, text=True, timeout=120)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("| Tool |", ok.stdout)
            self.assertIn("ping_studio", ok.stdout)

            # Same script, MCP transport: it must benchmark the /mcp round trip too, not
            # only POST /api/jobs. (This coverage used to live against a real bridge with
            # no Studio peer, where the "measurement" was the bridge's own refusal.)
            mcp = subprocess.run([sys.executable, script, "--url", f"local={base}", "--token", "good-token",
                                  "--transport", "mcp", "--tools", "get_studio_state",
                                  "--runs", "2", "--warmup", "0", "--markdown"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(mcp.returncode, 0, mcp.stdout + mcp.stderr)
            self.assertIn("get_studio_state", mcp.stdout)
            self.assertIn("| Tool |", mcp.stdout)

            denied = subprocess.run([sys.executable, script, "--url", f"local={base}", "--token", "nope",
                                     "--runs", "2"], capture_output=True, text=True, timeout=120)
            self.assertEqual(denied.returncode, 2)
            self.assertIn("token rejected", denied.stderr)

            # v6.1.0 (P3-T7): a target that outlives its wait window comes back "queued"
            # with no error, which used to be recorded as a latency sample - so the tool
            # printed p50 == --timeout, errors 0, exit 0 for a bridge with nothing
            # connected. Only a "done" job counts now.
            class StalledBridge(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"peers": [{"peerId": "ghost", "online": True}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    self.rfile.read(length)
                    body = json.dumps({"id": "job-9", "status": "queued"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            stalled = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StalledBridge)
            threading.Thread(target=stalled.serve_forever, daemon=True).start()
            stall_base = f"http://127.0.0.1:{stalled.server_address[1]}"
            try:
                queued = subprocess.run([sys.executable, script, "--url", f"local={stall_base}",
                                         "--tools", "ping_studio", "--runs", "1", "--warmup", "0"],
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(queued.returncode, 4, queued.stdout + queued.stderr)
                self.assertIn("every request failed", queued.stderr)
                self.assertIn("still queued", queued.stderr + queued.stdout)
                # ... and nothing on stdout at all: a zero-measurement run used to print
                # a table anyway, which is what gets pasted into docs/OPS.md as a budget.
                self.assertEqual(queued.stdout.strip(), "")
            finally:
                stalled.shutdown()
                stalled.server_close()
        finally:
            fake.shutdown()
            fake.server_close()

    def test_operator_scripts_fail_loudly_without_a_studio_peer(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        acceptance = subprocess.run(
            [sys.executable, os.path.join(repo, "jobs", "live_acceptance.py"),
             "--url", self.base, "--token", self.admin_token],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(acceptance.returncode, 1)
        self.assertIn("no Studio peer", acceptance.stdout)
        self.assertIn("bridge-reachable", acceptance.stdout)

        drill = subprocess.run(
            [sys.executable, os.path.join(repo, "jobs", "drill_studio_kill.py"),
             "--url", self.base, "--token", self.admin_token, "--wait", "5"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(drill.returncode, 3)
        self.assertIn("no Studio peer", drill.stderr)

        # v6.1.0 (P3-T7): the third surviving operator job, which documents its own exit
        # codes (0 measured, 2 token rejected, 3 no Studio peer, 4 every request failed).
        latency = subprocess.run(
            # One tool, one run, no warm-up and a short per-job wait: with no peer the
            # script still waits out --timeout (default 60s) per attempt, and 3 tools x
            # 3 attempts would outlast this test by an order of magnitude.
            [sys.executable, os.path.join(repo, "jobs", "measure_tunnel_latency.py"),
             "--url", self.base, "--token", self.admin_token, "--tools", "ping_studio",
             "--runs", "1", "--warmup", "0", "--timeout", "5"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(latency.returncode, 3, latency.stdout + latency.stderr)
        self.assertIn("no Studio peer", latency.stderr)
        self.assertIn("nothing to time", latency.stderr)

    # -- v5.2: maintenance pause, automatic sweeper, ops resources -----------

    def test_queue_pause_holds_jobs_until_resumed(self):
        status, paused = self._req("/api/queue/pause", method="POST",
                                   body={"reason": "maintenance window"}, token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["reason"], "maintenance window")

        job, _ = self.state.enqueue_job("ping", note="during pause")
        peer = self.state.record_poll({"peer": ["peer-pause"], "dm": ["edit"], "place": ["p"], "placeId": ["1"]})
        self.assertIsNone(self.state.poll_for_job(peer, wait_seconds=0.2))
        with self.state.lock:
            self.assertEqual(self.state.jobs[job["id"]]["status"], "queued")

        status, health = self._req("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["queuePaused"])

        status, resumed = self._req("/api/queue/resume", method="POST", body={}, token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertFalse(resumed["paused"])
        claimed = self.state.poll_for_job(peer, wait_seconds=1.0)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], job["id"])

        _, ops = self._req("/api/ops", token=self.admin_token)
        self.assertIn("queue", ops)
        self.assertFalse(ops["queue"]["paused"])
        self.assertIn("sweeper", ops)
        self.assertIn("jobLatency", ops)
        # Pausing requires admin, not a read token.
        reader = self.state.tokens.create("pause-reader", role="read", rate_limit=50)
        denied = self._req("/api/queue/pause", method="POST", body={}, token=reader["token"])
        self.assertEqual(denied[0], 403)

    def test_automatic_sweeper_releases_stale_tasks_and_counts_them(self):
        bus = self.state.bus
        ghost = bus.handle({"action": "register", "name": "Ghost", "role": "qa"})
        task = bus.handle({"action": "task_create", "title": "Ghost task", "createdBy": ghost["id"]})
        bus.handle({"action": "task_claim", "taskId": task["id"], "agentId": ghost["id"]})
        bus.agents[ghost["id"]]["lastSeen"] = time.time() - 5000

        swept = self.state.auto_sweep()
        self.assertEqual(swept["tasksReaped"], 1)
        self.assertEqual(bus.tasks[task["id"]]["status"], "todo")
        self.assertEqual(self.state._sweeps, 1)
        self.assertTrue(self.state._last_sweep)

        metrics = self.state.metrics_snapshot()
        names = {c["name"]: c["value"] for c in metrics["counters"]}
        self.assertGreaterEqual(names.get("bridge_agents_reaped_total", 0), 1)
        audit = self.state.telemetry.audit.tail(5)["entries"]
        self.assertTrue(any(e["action"] == "bus.sweep" for e in audit))

        # A quiet sweep is silent (no new alert message) and still counts a cycle.
        bus.agents[ghost["id"]]["lastSeen"] = time.time()
        quiet = self.state.auto_sweep()
        self.assertEqual(quiet["tasksReaped"], 0)
        self.assertEqual(self.state._sweeps, 2)
        self.assertEqual(len([m for m in bus.messages if m["kind"] == "alert"]), 1)

        # Latency summary surfaces per-tool percentiles once jobs have durations.
        with self.state.lock:
            self.state.jobs["job-lat"] = {
                "id": "job-lat", "type": "ping_studio", "status": "done", "note": "lat",
                "ok": True, "error": None, "result": None, "duration_ms": 42.0,
                "created": time.time(), "finished": time.time(),
            }
            self.state.history.append("job-lat")
        summary = self.state._job_latency_summary()
        self.assertIn("ping_studio", summary)
        self.assertEqual(summary["ping_studio"]["p50"], 42.0)

    def test_bridge_ops_control_actions_and_ops_resources(self):
        from mcp_core import MCPDispatcher, RESOURCES
        uris = [r["uri"] for r in RESOURCES]
        for expected in ("mcp://server-card.json", "studio://jobs", "studio://handoff",
                         # v6.1.0 (P5-M2): the kit cross-check and the posture report.
                         "mcp://kit/integrity", "mcp://bridge/policy"):
            self.assertIn(expected, uris)
        self.assertEqual(len(uris), len(set(uris)), "a resource URI is registered twice")

        dispatcher = MCPDispatcher(self.state.mcp_client)
        paused = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "bridge_ops", "arguments": {"action": "queue_pause", "reason": "unit test"}},
        })
        self.assertFalse(paused["result"].get("isError"), paused)
        self.assertTrue(self.state.queue_paused)
        resumed = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "bridge_ops", "arguments": {"action": "queue_resume"}},
        })
        self.assertFalse(resumed["result"].get("isError"), resumed)
        self.assertFalse(self.state.queue_paused)

        self.state.bus.handle({"action": "register", "name": "Resource Probe", "role": "qa"})
        handoff = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 3, "method": "resources/read",
            "params": {"uri": "studio://handoff"},
        })
        text = handoff["result"]["contents"][0]["text"]
        self.assertIn("# Agent handoff brief", text)
        self.assertIn("Resource Probe", text)

        jobs = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 4, "method": "resources/read",
            "params": {"uri": "studio://jobs"},
        })
        payload = json.loads(jobs["result"]["contents"][0]["text"])
        for key in ("queue", "sweeper", "health", "jobLatency", "recentJobs"):
            self.assertIn(key, payload)

    def test_cli_queue_pause_status_resume(self):
        env = dict(os.environ, BRIDGE_URL=self.base, BRIDGE_TOKEN=self.admin_token)
        cli = [sys.executable, str(HERE / "arena_studio.py"), "queue"]

        paused = subprocess.run(cli + ["pause", "--reason", "cli smoke"], env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(paused.returncode, 0, msg=paused.stdout + paused.stderr)
        self.assertTrue(json.loads(paused.stdout)["paused"])
        self.assertTrue(self.state.queue_paused)

        status = subprocess.run(cli + ["status"], env=env, capture_output=True,
                                text=True, encoding="utf-8", timeout=30)
        self.assertEqual(status.returncode, 0, msg=status.stdout + status.stderr)
        report = json.loads(status.stdout)
        self.assertTrue(report["queue"]["paused"])
        self.assertEqual(report["queue"]["reason"], "cli smoke")
        self.assertIn("sweeper", report)

        resumed = subprocess.run(cli + ["resume"], env=env, capture_output=True,
                                 text=True, encoding="utf-8", timeout=30)
        self.assertEqual(resumed.returncode, 0, msg=resumed.stdout + resumed.stderr)
        self.assertFalse(json.loads(resumed.stdout)["paused"])
        self.assertFalse(self.state.queue_paused)

        # `studios` CLI mirrors /api/studios (empty fleet here, but the shape holds).
        studios = subprocess.run(cli[:-1] + ["studios", "list"], env=env, capture_output=True,
                                 text=True, encoding="utf-8", timeout=30)
        self.assertEqual(studios.returncode, 0, msg=studios.stdout + studios.stderr)
        fleet = json.loads(studios.stdout)
        self.assertEqual(fleet["count"], 0)
        self.assertIn("studios", fleet)

    # -- v5.3: multi-studio fleet, modern MCP era, tasks ---------------------

    def _two_studios(self):
        alpha = self.state.record_poll({"peer": ["peer-alpha"], "dm": ["edit"], "place": ["Alpha"],
                                        "placeId": ["111"], "gameId": ["9001"], "pv": ["3.1"]})
        beta = self.state.record_poll({"peer": ["peer-beta"], "dm": ["edit"], "place": ["Beta"],
                                       "placeId": ["222"], "gameId": ["9002"], "pv": ["3.1"]})
        return alpha, beta

    def test_fleet_list_pin_routing_and_persistence(self):
        alpha, beta = self._two_studios()
        status, fleet = self._req("/api/studios", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(fleet["count"], 2)
        self.assertEqual(fleet["routing"], "auto")
        ids = [s["peerId"] for s in fleet["studios"]]
        self.assertEqual(ids, ["peer-alpha", "peer-beta"])
        self.assertEqual([s["defaultTarget"] for s in fleet["studios"]], [True, False])

        status, pinned = self._req("/api/studios", method="POST",
                                   body={"action": "set_active", "peerId": "peer-beta"},
                                   token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(pinned["active"], "peer-beta")

        job, _ = self.state.enqueue_job("ping", note="pinned routing")
        self.assertIsNone(self.state.poll_for_job(alpha, wait_seconds=0.1))
        claimed = self.state.poll_for_job(beta, wait_seconds=0.5)
        self.assertEqual(claimed["id"], job["id"])
        self.state.complete_job({"id": job["id"], "ok": True, "result": {"pong": True}, "peerId": "peer-beta"})

        # The pin survives a restart (fleet.json in the state dir).
        reloaded = BridgeState(token=self.admin_token, state_dir=self.tmp)
        try:
            self.assertEqual(reloaded.fleet_snapshot()["pinned"], "peer-beta")
        finally:
            reloaded._reaper_stop.set()

        # A closed pinned Studio must not stall the queue: routing falls back to auto.
        self.state.peers["peer-beta"]["lastPoll"] = time.time() - 300
        self.assertTrue(self.state.fleet_snapshot()["routing"] == "auto")
        job2, _ = self.state.enqueue_job("ping", note="fallback routing")
        self.assertIsNotNone(self.state.poll_for_job(alpha, wait_seconds=0.5))
        self.state.complete_job({"id": job2["id"], "ok": True, "result": {}, "peerId": "peer-alpha"})

        status, cleared = self._req("/api/studios", method="POST", body={"action": "clear_active"},
                                    token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertIsNone(cleared["active"])

        # Unknown peers are a 404, not a silent success.
        bad = self._req("/api/studios", method="POST", body={"action": "set_active", "peerId": "nope"},
                        token=self.admin_token)
        self.assertEqual(bad[0], 404)

    def test_fleet_labels_broadcast_and_write_refusal(self):
        _alpha, _beta = self._two_studios()
        status, labelled = self._req("/api/studios", method="POST",
                                     body={"action": "label", "peerId": "peer-beta", "label": "Beta Main"},
                                     token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(labelled["label"], "Beta Main")
        _, fleet = self._req("/api/studios", token=self.admin_token)
        self.assertEqual([s["label"] for s in fleet["studios"]], ["Alpha (edit)", "Beta Main"])

        # Broadcast fans the job out to every online peer and collects results.
        def serve(peer):
            job = self.state.poll_for_job(peer, wait_seconds=3.0)
            if job:
                self.state.complete_job({"id": job["id"], "ok": True, "result": {"pong": peer["peerId"]},
                                         "peerId": peer["peerId"]})

        peers = [self.state.peers["peer-alpha"], self.state.peers["peer-beta"]]
        threads = [threading.Thread(target=serve, args=(p,), daemon=True) for p in peers]
        for th in threads:
            th.start()
        status, result = self._req("/api/studios", method="POST",
                                   body={"action": "broadcast", "type": "ping", "timeout": 8},
                                   token=self.admin_token)
        for th in threads:
            th.join(timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(result["peers"], 2)
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual({r["peerId"] for r in result["results"]}, {"peer-alpha", "peer-beta"})
        self.assertEqual(result["results"][0]["result"]["pong"], "peer-alpha")

        # Mutating kinds are refused — a broadcast must never edit every place.
        with self.assertRaises(ValueError):
            self.state.broadcast(kind="write_script", payload={}, timeout=1)
        refused = self._req("/api/studios", method="POST",
                            body={"action": "broadcast", "type": "write_script", "timeout": 1},
                            token=self.admin_token)
        self.assertEqual(refused[0], 400)

    def test_fleet_mcp_tool_and_resource(self):
        self._two_studios()
        from mcp_core import MCPDispatcher
        dispatcher = MCPDispatcher(self.state.mcp_client)
        listed = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "studio_fleet", "arguments": {"action": "list"}},
        })
        self.assertFalse(listed["result"]["isError"], listed)
        structured = listed["result"]["structuredContent"]
        self.assertEqual(structured["count"], 2)

        pinned = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "studio_fleet", "arguments": {"action": "set_active", "peerId": "peer-alpha"}},
        })
        self.assertEqual(pinned["result"]["structuredContent"]["active"], "peer-alpha")

        resource = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 3, "method": "resources/read",
            "params": {"uri": "studio://studios"},
        })
        payload = json.loads(resource["result"]["contents"][0]["text"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["pinned"], "peer-alpha")

        # Broadcast through MCP with a write-only tool name is rejected.
        bad = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "studio_fleet", "arguments": {"action": "broadcast", "broadcastTool": "script_read",
                                                             "timeout": 1}},
        })
        self.assertTrue(bad["result"]["isError"])
        self.assertIn("path", bad["result"]["content"][0]["text"])

    def test_modern_mcp_era_discover_resulttype_and_headers(self):
        from mcp_core import MCPDispatcher, MODERN_PROTOCOL_VERSION
        dispatcher = MCPDispatcher(self.state.mcp_client)
        discover = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})
        result = discover["result"]
        self.assertIn(MODERN_PROTOCOL_VERSION, result["supportedVersions"])
        self.assertIn("tasks", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "arena-roblox-studio-mcp")

        # Version travels per request in _meta; unknown versions get -32022.
        rejected = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 2, "method": "tools/list",
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2019-01-01"},
        })
        self.assertEqual(rejected["error"]["code"], -32022)
        self.assertIn("supportedVersions", rejected["error"]["data"])

        modern = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 3, "method": "tools/list",
            "_meta": {"io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL_VERSION},
        })
        self.assertEqual(modern["result"]["resultType"], "complete")
        self.assertEqual(modern["result"]["ttlMs"], 60000)
        self.assertEqual(modern["result"]["cacheScope"], "private")

        legacy = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        self.assertNotIn("resultType", legacy["result"])

        # Over HTTP the version can ride in MCP-Protocol-Version and the routing
        # headers must agree with the body (-32020 when they do not).
        req = urllib.request.Request(
            self.base + "/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/list"}).encode(),
            headers={"Authorization": f"Bearer {self.admin_token}",
                     "Content-Type": "application/json",
                     "MCP-Protocol-Version": MODERN_PROTOCOL_VERSION},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode())
        self.assertEqual(payload["result"]["resultType"], "complete")


        mismatch = urllib.request.Request(
            self.base + "/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/list"}).encode(),
            headers={"Authorization": f"Bearer {self.admin_token}",
                     "Content-Type": "application/json",
                     "Mcp-Method": "tools/call"},
            method="POST",
        )
        try:
            urllib.request.urlopen(mismatch, timeout=20)
            self.fail("expected -32020 for a Mcp-Method/body mismatch")
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read().decode())
            self.assertEqual(exc.code, 400)
            self.assertEqual(body["error"]["code"], -32020)

    def test_long_tools_are_auto_tasked_without_waiting_for_the_http_response(self):
        dispatcher = self.state.mcp_dispatcher
        started = threading.Event()
        release = threading.Event()
        def slow_tool(name, args):
            started.set()
            release.wait(2)
            return {"isError": False, "structuredContent": {"ok": True}, "content": []}
        dispatcher._invoke_tool = slow_tool
        begin = time.monotonic()
        _, response = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 10,
            "method": "tools/call", "params": {"name": "self_test", "arguments": {"includeStudioSmoke": False},
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}, token=self.admin_token)
        elapsed = time.monotonic() - begin
        self.assertLess(elapsed, 0.5, "self_test must return a task handle instead of holding HTTP open")
        self.assertIn("result", response, msg=json.dumps(response))
        handle = response["result"]
        self.assertEqual(handle["resultType"], "task")
        self.assertTrue(handle["taskId"].startswith("task-"))
        print(f"AUTO_TASK_HTTP status=200 elapsed={elapsed:.3f}s taskId={handle['taskId']} poll=tasks/get")
        self.assertTrue(started.wait(1))
        _, polled = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 11,
            "method": "tasks/get", "params": {"taskId": handle["taskId"]}}, token=self.admin_token)
        self.assertIn(polled["result"]["status"], ("working", "completed"))
        release.set()

    def test_self_test_marks_unexecuted_fixtures_not_measured(self):
        from mcp_core import run_bridge_self_test
        output = ('ARENA_TOOL_METRICS={"diagnose_connection":{"calls":1,"durationSec":0.01,"status":"pass"},"generate_mesh":{"calls":1,"durationSec":0.02,"status":"pass"}}\n'
                  'Ran 1 test\nFAILED')
        # F2 (2026-12-27): the suite stage spawns via Popen (so cancel can kill
        # it), delegates still via subprocess.run; fake both boundaries.
        fake_proc = mock.Mock(returncode=1)
        fake_proc.communicate.return_value = (output, None)
        with mock.patch("subprocess.Popen", return_value=fake_proc), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="")):
            result = run_bridge_self_test(self.state.mcp_client, include_studio_smoke=False, timeout=600)
        by_name = {row["tool"]: row for row in result["toolMatrix"]}
        self.assertEqual(by_name["diagnose_connection"]["status"], "pass")
        self.assertEqual(by_name["generate_mesh"]["status"], "pass")
        self.assertEqual(by_name["capture_viewport"]["status"], "not_measured")
        self.assertEqual(by_name["capture_viewport"]["testedBy"], "no_end_to_end_fixture_executed")
        self.assertNotIn("capture_viewport", [row["tool"] for row in result["toolMatrix"] if row["status"] == "fail"])

        # Metrics are evidence even when the bounded diagnostic tail no longer
        # contains the record.  This guards against silently losing coverage as
        # the tool catalog grows.
        metrics = 'ARENA_TOOL_METRICS={"diagnose_connection":{"calls":1,"status":"pass"}}\n'
        fake_proc.communicate.return_value = (metrics + ("x" * 13000), None)
        with mock.patch("subprocess.Popen", return_value=fake_proc), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="")):
            result = run_bridge_self_test(self.state.mcp_client, include_studio_smoke=False, timeout=600)
        by_name = {row["tool"]: row for row in result["toolMatrix"]}
        self.assertEqual(by_name["diagnose_connection"]["status"], "pass")
        self.assertLessEqual(len(result["suite"]["outputTail"]), 12000)

    def test_mcp_tasks_lifecycle(self):
        from mcp_core import MCPDispatcher
        dispatcher = MCPDispatcher(self.state.mcp_client)
        created = dispatcher.handle_payload({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "studio_fleet", "arguments": {"action": "list"},
                       "task": {"ttl": 60000}},
        })
        task = created["result"]
        self.assertEqual(task["resultType"], "task")
        self.assertTrue(task["taskId"].startswith("task-"))
        self.assertEqual(task["status"], "working")
        self.assertEqual(task["pollIntervalMs"], 1000)

        deadline = time.time() + 10
        status = "working"
        while time.time() < deadline:
            got = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 2, "method": "tasks/get",
                                             "params": {"taskId": task["taskId"]}})
            status = got["result"]["status"]
            if status in ("completed", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(status, "completed")

        result = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 3, "method": "tasks/result",
                                            "params": {"taskId": task["taskId"], "timeoutMs": 5000}})
        payload = result["result"]
        self.assertEqual(payload["_meta"]["io.modelcontextprotocol/related-task"]["taskId"], task["taskId"])
        self.assertFalse(payload["isError"])
        self.assertTrue(payload["structuredContent"]["studios"] == [])

        listing = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 4, "method": "tasks/list"})
        self.assertEqual(len(listing["result"]["tasks"]), 1)

        unknown = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 5, "method": "tasks/get",
                                             "params": {"taskId": "task-nope"}})
        self.assertEqual(unknown["error"]["code"], -32602)

        # A cancelled task reports cancelled and keeps its terminal state.
        cancelled = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 6, "method": "tasks/cancel",
                                               "params": {"taskId": task["taskId"]}})
        self.assertEqual(cancelled["result"]["status"], "completed")  # finished tasks are untouched

        tools = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        self.assertEqual(tools["result"]["tools"][0]["execution"]["taskSupport"], "optional")

    def test_dashboard_fleet_strip_motion_and_health_fields(self):
        # The markup, the styles and the behaviour live in three files now
        # (P4-D1), so the whole-page assertions read the bundle.
        html = bridge_server.dashboard_html()
        for needle in ("fleet-bar", "fleet-chips"):
            self.assertIn(needle, html)
        bundle = dashboard_bundle()
        for needle in ("fleet-bar", "fleet-chips", "studio-card", "broadcastPing",
                       "prefers-reduced-motion", "animateValue", "brand"):
            self.assertIn(needle, bundle, needle)
        status, health = self._req("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("studios", health)
        self.assertEqual(health["studios"]["count"], 0)
        self.assertIn("protocolVersions", self._req("/api/ops", token=self.admin_token)[1]["mcp"])

    # -- v5.3.1: the "tunnel page looks frozen" trap --------------------------

    def test_dashboard_needs_token_off_loopback_and_says_so(self):
        """A dashboard opened through a tunnel/LAN address gets no token from
        /api/local-boot, so every /api call 401s. The page must surface that
        instead of silently keeping stale numbers."""
        html = bridge_server.dashboard_html()
        self.assertIn("auth-banner", html)
        self.assertNotIn("__BRIDGE_VERSION__", html)
        bundle = dashboard_bundle()
        self.assertIn("saveToken", bundle)
        self.assertIn("apiFetch", bundle)
        self.assertIn("PAGE_VERSION", bundle)
        self.assertIn(f'PAGE_VERSION = "{bridge_server.VERSION}"', bundle)

        # P5-U1: the posture panel is part of the *served* document, not only the
        # static file, so an operator who opens the console sees it with no build
        # step. Its data comes from /api/policy — which, as this same test shows,
        # refuses a page opened through a tunnel or LAN address — so the panel has
        # to degrade to an explicit UNAVAILABLE state instead of keeping numbers
        # from a report it could not read.
        self.assertIn('id="policy-banner"', html)
        self.assertIn('data-act="refreshPolicy"', html)
        self.assertIn("policyUnavailable", bundle)
        self.assertIn("nothing below is a measurement", bundle)
        posture_proxied = urllib.request.Request(
            self.base + "/api/policy", headers={"CF-Connecting-IP": "203.0.113.9"})
        with self.assertRaises(urllib.error.HTTPError) as posture_denied:
            urllib.request.urlopen(posture_proxied, timeout=15)
        self.assertEqual(posture_denied.exception.code, 401)

        # v6.1.0 (P0-S2): loopback no longer means "here is the owner token".
        # An unauthenticated page still boots (so it can render the banner) but
        # gets no credential; an admin caller does.
        req = urllib.request.Request(self.base + "/api/local-boot")
        with urllib.request.urlopen(req, timeout=15) as resp:
            boot = json.loads(resp.read().decode())
        self.assertTrue(boot["local"])
        self.assertEqual(boot["token"], "")
        self.assertTrue(boot["tokenRequired"])
        self.assertTrue(boot["tokenWithheld"])
        self.assertFalse(boot["authenticated"])
        admin_req = urllib.request.Request(
            self.base + "/api/local-boot",
            headers={"X-Arena-Token": self.admin_token})
        with urllib.request.urlopen(admin_req, timeout=15) as resp:
            boot_admin = json.loads(resp.read().decode())
        self.assertEqual(boot_admin["token"], self.admin_token)
        self.assertTrue(boot_admin["authenticated"])

        # Tunnel / LAN: a forwarded client address is never loopback.
        proxied = urllib.request.Request(self.base + "/api/local-boot",
                                         headers={"CF-Connecting-IP": "203.0.113.9"})
        with urllib.request.urlopen(proxied, timeout=15) as resp:
            boot_remote = json.loads(resp.read().decode())
        self.assertFalse(boot_remote["local"])
        self.assertEqual(boot_remote["token"], "")
        self.assertTrue(boot_remote["tokenRequired"])

        # And the API really does refuse that page until a token is supplied.
        state_proxied = urllib.request.Request(self.base + "/api/state",
                                               headers={"CF-Connecting-IP": "203.0.113.9"})
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(state_proxied, timeout=15)
        self.assertEqual(denied.exception.code, 401)
        authed = urllib.request.Request(self.base + "/api/state",
                                        headers={"CF-Connecting-IP": "203.0.113.9",
                                                 "Authorization": f"Bearer {self.admin_token}"})
        with urllib.request.urlopen(authed, timeout=15) as resp:
            self.assertEqual(resp.status, 200)

    def test_dashboard_asset_library_and_kit_endpoints(self):
        bundle = dashboard_bundle()
        self.assertIn("/api/kit/catalog?category=all&format=full", bundle)
        self.assertIn("format: 'full'", bundle)
        self.assertIn("previewDungeonLayout", bundle)
        self.assertIn("runMechanicBuilder", bundle)

        # v6.1.0 (P0-S6): kit *source* needs `read`; the CC0 *metadata* index the
        # gallery renders from stays public. `format=full` on a category is a
        # listing (name/path/bytes), so it is the public half of that split.
        st_open, open_cat = self._req("/api/kit/catalog?category=all&format=full")
        self.assertEqual(st_open, 200, "the dashboard gallery must render before it has a token")
        self.assertGreaterEqual(len(open_cat.get("images") or []), 3700)
        self.assertGreaterEqual(len(open_cat.get("models") or []), 520)
        self.assertGreaterEqual(len(open_cat.get("audio") or []), 45)
        self.assertGreaterEqual(len(open_cat.get("modules") or []), 25)
        self.assertGreaterEqual(len(open_cat.get("systems") or []), 20)
        self.assertGreaterEqual(len(open_cat.get("prefabs") or []), 26)
        self.assertEqual(len(open_cat.get("proceduralPresets") or []), 38)
        self.assertEqual(len(open_cat.get("audioSynthSpecs") or []), 12)
        self.assertNotIn("--!strict", json.dumps(open_cat)[:200000],
                         "a public listing must not carry Luau source")

        # The source half of the split stays behind `read`.
        st_src, src_body = self._req("/api/kit/catalog?category=modules&item=NetworkGuard")
        self.assertEqual(st_src, 401)
        self.assertNotIn("NetworkGuard", json.dumps(src_body))
        st_item, item = self._req("/api/kit/catalog?category=modules&item=NetworkGuard",
                                  token=self.admin_token)
        self.assertEqual(st_item, 200)
        self.assertGreater(len(item.get("content") or ""), 500)

        st_cat, cat = self._req("/api/kit/catalog?category=all&format=full",
                                token=self.admin_token)
        self.assertEqual(st_cat, 200)
        self.assertGreaterEqual(len(cat.get("images") or []), 3700)
        self.assertGreaterEqual(len(cat.get("models") or []), 520)
        self.assertGreaterEqual(len(cat.get("audio") or []), 45)
        self.assertGreaterEqual(len(cat.get("modules") or []), 25)
        self.assertGreaterEqual(len(cat.get("systems") or []), 20)
        self.assertGreaterEqual(len(cat.get("prefabs") or []), 26)
        self.assertEqual(len(cat.get("proceduralPresets") or []), 38)
        self.assertEqual(len(cat.get("audioSynthSpecs") or []), 12)

        st_ci, ci = self._req("/api/kit/cloud-icons?query=shield&limit=10")
        self.assertEqual(st_ci, 200)
        self.assertEqual(ci.get("totalCatalogIcons"), 4811)
        self.assertGreaterEqual(len(ci.get("icons") or []), 1)

        with urllib.request.urlopen(self.base + "/api/kit/procedural/icon_key.png", timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(8), b"\x89PNG\r\n\x1a\n")

        with urllib.request.urlopen(self.base + "/api/kit/synth-audio/horror_heartbeat.wav", timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(4), b"RIFF")

        with urllib.request.urlopen(self.base + "/api/kit/thumbnail/audio/click_001.png", timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(8), b"\x89PNG\r\n\x1a\n")

    def test_setup_dry_run_explains_the_tunnel_plan(self):
        import setup as bridge_setup
        cmd = ["python", "server.py", "--port", "8077"]
        supervised = "\n".join(line for line, _ in
                              bridge_setup.describe_launch(cmd, True, "auto", None, 8077))
        self.assertIn("Dry run", supervised)
        self.assertIn("supervised auto", supervised)
        self.assertIn("http://127.0.0.1:8077", supervised)

        local_only = "\n".join(line for line, _ in
                               bridge_setup.describe_launch(cmd, False, "auto", None, 8077))
        self.assertIn("not requested", local_only)

        external = "\n".join(line for line, _ in
                              bridge_setup.describe_launch(cmd, False, "auto", "https://x.example", 8077))
        self.assertIn("external https://x.example", external)

    def test_studio_plugin_dashboard_embeds_generated_mark_and_status_cards(self):
        import base64
        plugin_source = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        for needle in ("mountStudioDashboardMark", "EditableImage", "ImageContent = Content.fromObject(editable)",
                       "ScrollingFrame", "JOBS COMPLETED", "LATEST ACTIVITY", "STOP PLAYTEST",
                       "CLEAN TEMP RUNNERS", "FallbackMark", "addButtonMotion", "TweenService:Create(stroke",
                       "MouseButton1Down"):
            self.assertIn(needle, plugin_source)
        match = re.search(r"local STUDIO_MARK_RLE = table.concat\(\{(.*?)\n\}\)",
                          plugin_source, re.S)
        self.assertIsNotNone(match, "the plugin mark must be embedded as a local payload")
        chunks = re.findall(r'"([A-Za-z0-9+/=]+)"', match.group(1))
        encoded = base64.b64decode("".join(chunks), validate=True)
        self.assertEqual(len(encoded), 2494)
        self.assertEqual(sum(encoded[0::2]), 64 * 64)
        self.assertTrue(all(index < 16 for index in encoded[1::2]))

    # -- tunnel supervisor --------------------------------------------------

    def test_tunnel_supervisor_scrapes_url_and_restarts(self):
        from tunnel_manager import TunnelManager
        fake = os.path.join(self.tmp, "fake-cloudflared")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "print('INF Requesting new quick Tunnel...', flush=True)\n"
                "print('INF |  https://unit-test-tunnel.trycloudflare.com  |', flush=True)\n"
                "time.sleep(30)\n"
            )
        os.chmod(fake, 0o755)
        tunnel = TunnelManager(port=self.port, binary=fake, flavor="cloudflared",
                               state_dir=self.tmp, health_interval=3600)
        try:
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response()):
                started = tunnel.start()
                self.assertIn(started["state"], ("starting", "online"))
                for _ in range(60):
                    if tunnel.status()["state"] == "online":
                        break
                    time.sleep(0.1)
                status = tunnel.status()
                self.assertEqual(status["state"], "online")
                self.assertEqual(status["publicUrl"], "https://unit-test-tunnel.trycloudflare.com")
                self.assertEqual(status["mcpEndpoint"], "https://unit-test-tunnel.trycloudflare.com/mcp")
                self.assertTrue(status["running"])
                stopped = tunnel.stop()
                self.assertEqual(stopped["state"], "stopped")
        finally:
            tunnel.stop()

        # Named Cloudflare tunnels use `run --token`, never a quick-tunnel `--url`.
        named = TunnelManager(port=self.port, binary=fake, flavor="cloudflared",
                              named_token="eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0=", state_dir=self.tmp)
        named._detect()
        cmd = named._command()
        self.assertIn("run", cmd)
        self.assertIn("--token", cmd)
        self.assertNotIn("--url", cmd)
        self.assertNotIn("http://127.0.0.1", " ".join(cmd))
        self.assertTrue(named.status()["named"])

        # A named connector with no configured hostname reports state=online
        # with publicUrl=None (the hostname lives only in Cloudflare). The
        # terminal must name that instead of the generic "no public URL yet".
        named.state = "online"
        named.binary = fake
        named_status = named.status()
        self.assertTrue(named_status["named"])
        self.assertIsNone(named_status["publicUrl"])
        self.assertIn("--tunnel-name", named_status["namedUrlHint"] or "")
        named_message = bridge_setup.tunnel_pending_message(named_status)
        self.assertIn("named Cloudflare tunnel is connected", named_message)
        self.assertIn("--tunnel-name <hostname>", named_message)
        self.assertIn("clear TUNNEL_TOKEN", named_message)
        self.assertNotIn("can take a few seconds", named_message)
        coded_message = bridge_setup.tunnel_pending_message(
            {**named_status, "lastErrorCode": "named_no_url"})
        self.assertIn("named Cloudflare tunnel is connected", coded_message)

        # No binary -> explicit unavailable state with install hints, never a crash.
        with mock.patch("tunnel_manager.find_tunnel_binary", return_value=(None, None)):
            missing = TunnelManager(port=self.port, state_dir=self.tmp)
            result = missing.start()
        self.assertEqual(result["state"], "unavailable")
        self.assertIn("cloudflared", result["lastError"])
        self.assertTrue(result["installHints"])

    def test_scraped_hostname_waits_for_exact_public_health_before_exposure(self):
        from tunnel_manager import TunnelManager
        hostname = "https://health-gated-test.trycloudflare.com"
        fake = Path(self.tmp) / "fake-gated-tunnel"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import time\n"
            f"print('INF | {hostname} | host={hostname.split('://', 1)[1]}', flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        tunnel = TunnelManager(port=self.port, binary=str(fake), flavor="cloudflared",
                               state_dir=self.tmp, health_interval=3600,
                               probe_on_connect=False)
        try:
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response(version="7.0.1")):
                tunnel.start()
                deadline = time.time() + 5
                while time.time() < deadline and not tunnel.status()["health"]["probes"]:
                    time.sleep(0.05)
                pending = tunnel.status()
                self.assertGreater(pending["health"]["probes"], 0)
                self.assertTrue(pending["urlVerificationPending"])
                self.assertIsNone(pending["publicUrl"])
                self.assertIsNone(pending["mcpEndpoint"])
                self.assertIsNone(pending["mcpUrl"])
                self.assertNotIn("candidateUrl", pending)
                self.assertNotIn(hostname, json.dumps(pending))
                self.assertFalse(tunnel.state_path.exists(), "unverified candidates must not reach disk")
                self.assertEqual(pending["urlHistory"], [])
                self.assertFalse(pending["health"]["ok"])
                self.assertFalse(pending["health"]["versionMatch"])
                self.assertIn("version mismatch", pending["health"]["detail"])
                log_tail = "\n".join(pending["logTail"])
                self.assertIn("[unverified tunnel URL]", log_tail)
                self.assertNotIn(hostname.split("://", 1)[1], log_tail)
                self.assertIsNone(pending["health"]["bridgeVersion"],
                                  "an untrusted mismatched version is not echoed through status")
                message = bridge_setup.tunnel_pending_message(pending)
                self.assertIn("withheld", message)
                self.assertIn("8.6.5", message)
                self.assertNotIn(hostname, message)

            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response(
                                final_url="https://redirected.example/api/health")):
                redirected = tunnel.probe()
            self.assertFalse(redirected["ok"], "redirects must not satisfy the public route check")
            self.assertIn("redirected health route rejected", redirected["detail"])
            self.assertNotIn(hostname, json.dumps(tunnel.status()))
            self.assertFalse(tunnel.state_path.exists())

            bare_host = hostname.split("://", 1)[1]
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            side_effect=RuntimeError(f"network failure for {bare_host}/api/health")):
                failed = tunnel.probe()
            self.assertFalse(failed["ok"])
            self.assertNotIn(bare_host, json.dumps(tunnel.status()),
                             "probe diagnostics must not echo a pending hostname")

            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response(version="8.6.5")):
                verified = tunnel.probe()
            self.assertTrue(verified["ok"])
            status = tunnel.status()
            self.assertFalse(status["urlVerificationPending"])
            self.assertEqual(status["publicUrl"], hostname)
            self.assertEqual(status["mcpEndpoint"], hostname + "/mcp")
            self.assertEqual([entry["url"] for entry in status["urlHistory"]], [hostname])
            saved = json.loads(tunnel.state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["urlVerification"], "public-health-v1")
            self.assertEqual(saved["verifiedBridgeVersion"], "8.6.5")
            self.assertEqual(saved["lastKnownUrl"], hostname)
        finally:
            tunnel.stop()

    def test_cloudflare_429_is_preserved_and_retried_with_long_backoff(self):
        from tunnel_manager import RATE_LIMIT_INITIAL_BACKOFF, TunnelManager
        import setup as bridge_setup
        import server as bridge_server

        fake = Path(self.tmp) / "fake-rate-limited-cloudflared"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('INF Requesting new quick Tunnel on trycloudflare.com...', flush=True)\n"
            "print('quick tunnel provisioning failed with status 429', flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        tunnel = TunnelManager(port=self.port, binary=str(fake), flavor="cloudflared",
                               state_dir=self.tmp, probe_on_connect=False)
        try:
            with mock.patch("tunnel_manager.random.random", return_value=0.5):
                tunnel.start()
                deadline = time.time() + 5
                while time.time() < deadline:
                    status = tunnel.status()
                    if status["lastErrorCode"] == "rate_limited" and status["state"] == "reconnecting":
                        break
                    time.sleep(0.05)
                status = tunnel.status()
                self.assertEqual(status["state"], "reconnecting")
                self.assertEqual(status["lastErrorCode"], "rate_limited")
                self.assertIn("HTTP 429", status["lastError"])
                self.assertIn("quick tunnel provisioning failed with status 429", "\n".join(status["logTail"]),
                              "the final line of an exited current child must not be discarded")
                self.assertGreaterEqual(status["retryInSeconds"], RATE_LIMIT_INITIAL_BACKOFF - 1)
                self.assertLessEqual(status["retryInSeconds"], RATE_LIMIT_INITIAL_BACKOFF + 1)
                self.assertGreater(status["nextRetryAt"], time.time())
                message = bridge_setup.tunnel_pending_message(status)
                self.assertIn("rate-limited", message)
                self.assertIn("avoid repeated restarts", message)
                self.assertNotIn("can take a few seconds", message)
                remedy = bridge_server._tunnel_remedy("rate_limited")
                self.assertIn("repeated restarts", remedy)
                self.assertIn("named tunnel", remedy)

                retry_at = status["nextRetryAt"]
                restarted = tunnel.restart()
                self.assertEqual(restarted["state"], "reconnecting")
                self.assertEqual(restarted["lastErrorCode"], "rate_limited")
                self.assertAlmostEqual(restarted["nextRetryAt"], retry_at, delta=2.0,
                                       msg="an explicit restart must not bypass the provider cooldown")
                tunnel.stop()
        finally:
            tunnel.stop()
        self.assertIsNone(tunnel.status()["nextRetryAt"])

    def test_cloudflare_startup_stall_restarts_and_falls_back_to_http2(self):
        from tunnel_manager import TunnelManager

        fake = Path(self.tmp) / "fake-stalled-cloudflared"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import time\n"
            "print('INF Requesting new quick Tunnel on trycloudflare.com...', flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {
            "BRIDGE_TUNNEL_STARTUP_TIMEOUT": "0.3",
            "BRIDGE_TUNNEL_STARTUP_URL_TIMEOUT": "1.0",
        }):
            tunnel = TunnelManager(port=self.port, binary=str(fake), flavor="cloudflared",
                                   protocol="auto", state_dir=self.tmp, probe_on_connect=False)
            try:
                tunnel.start()
                deadline = time.time() + 5
                saw_stall = False
                while time.time() < deadline:
                    status = tunnel.status()
                    if status.get("lastErrorCode") == "startup_stalled":
                        saw_stall = True
                        break
                    time.sleep(0.02)
                self.assertTrue(saw_stall, tunnel.status())
                self.assertIn("did not produce a usable URL", tunnel.status()["lastError"])
                self.assertEqual(tunnel._fallback_protocol, "http2")
                self.assertIn("--protocol", tunnel._command())
                self.assertIn("http2", tunnel._command())
                self.assertTrue(any("startup stalled" in line for line in tunnel.status()["logTail"]))
            finally:
                tunnel.stop()

    def test_cloudflare_429_backoff_escalates_and_caps(self):
        from tunnel_manager import RATE_LIMIT_MAX_BACKOFF, TunnelManager

        tunnel = TunnelManager(port=self.port, state_dir=self.tmp)
        backoff = 1.0
        with mock.patch("tunnel_manager.random.random", return_value=0.5):
            for expected in (30.0, 60.0, 120.0, 240.0, 300.0, 300.0):
                delay, backoff = tunnel._rate_limit_backoff(backoff)
                self.assertEqual(delay, expected)
                self.assertLessEqual(delay, RATE_LIMIT_MAX_BACKOFF)

    def test_explicit_public_url_keeps_its_unmanaged_reporting_behavior(self):
        from tunnel_manager import TunnelManager
        manager = TunnelManager(port=self.port, public_url=self.base,
                                state_dir=self.tmp, health_interval=3600)
        initial = manager.status()
        self.assertEqual(initial["state"], "online")
        self.assertTrue(initial["running"])
        self.assertEqual(initial["publicUrl"], self.base)
        self.assertFalse(initial["urlVerificationPending"])
        self.assertEqual(manager.start()["publicUrl"], self.base)
        self.assertIsNone(manager._thread, "an external URL remains unmanaged")
        manager.last_error = "external path keeps its report-only diagnostics"
        with mock.patch("tunnel_manager.urllib.request.urlopen",
                        return_value=_mock_tunnel_health_response(version="other-bridge")):
            health = manager.probe()
        self.assertTrue(health["ok"], "explicit URL health semantics remain unchanged")
        self.assertFalse(health["versionMatch"])
        self.assertEqual(manager.status()["publicUrl"], self.base)
        self.assertEqual(manager.last_error, "external path keeps its report-only diagnostics")
        self.assertEqual(manager.stop()["publicUrl"], self.base)

    def test_legacy_unverified_tunnel_state_is_not_reexposed(self):
        from tunnel_manager import TunnelManager
        state_dir = Path(self.tmp) / "legacy-state"
        state_dir.mkdir()
        stale_url = "https://legacy-unverified.trycloudflare.com"
        (state_dir / "tunnel.json").write_text(json.dumps({
            "publicUrl": stale_url,
            "lastKnownUrl": stale_url,
            "urlHistory": [{"url": stale_url, "firstSeen": 1, "lastSeen": 1, "count": 1}],
        }), encoding="utf-8")
        manager = TunnelManager(port=self.port, state_dir=state_dir)
        status = manager.status()
        self.assertIsNone(status["lastKnownUrl"])
        self.assertEqual(status["urlHistory"], [])
        self.assertNotIn(stale_url, json.dumps(status))

    def test_superseded_process_output_and_probe_cannot_publish(self):
        import io
        from types import SimpleNamespace
        from tunnel_manager import TunnelManager
        stale_url = "https://stale-process.trycloudflare.com"
        current_proc = SimpleNamespace(poll=lambda: None)
        stale_proc = SimpleNamespace(
            stdout=io.StringIO(f"INF | {stale_url} |\n"), poll=lambda: None)
        manager = TunnelManager(port=self.port, state_dir=self.tmp)
        manager._proc = current_proc
        manager.state = "starting"
        manager._read_output(stale_proc)
        self.assertIsNone(manager.candidate_url)
        self.assertEqual(manager.status()["logTail"], [])

        class ProbeProc:
            def poll(self):
                return None

        probe_proc = ProbeProc()
        manager._proc = probe_proc
        with manager.lock:
            manager._set_candidate_unlocked(stale_url, source_proc=probe_proc)
        entered = threading.Event()
        release = threading.Event()

        def slow_health(_request, timeout=10):
            entered.set()
            if not release.wait(timeout=3):
                raise TimeoutError("test probe timed out")
            return _mock_tunnel_health_response()

        with mock.patch("tunnel_manager.urllib.request.urlopen", side_effect=slow_health):
            worker = threading.Thread(target=manager._probe_once, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(2), "probe did not reach the mocked health route")
            with manager.lock:
                manager._set_candidate_unlocked(
                    "https://replacement.trycloudflare.com", source_proc=probe_proc)
            release.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        status = manager.status()
        self.assertIsNone(status["publicUrl"])
        self.assertTrue(status["urlVerificationPending"])
        self.assertEqual(status["health"]["probes"], 0,
                         "a superseded probe result must not update readiness")
        self.assertEqual(status["urlHistory"], [])
        self.assertFalse(manager.state_path.exists())
        manager.stop_event.set()

    def test_exited_process_output_and_probe_cannot_publish(self):
        import io
        from tunnel_manager import TunnelManager

        hostname = "https://exited-process.trycloudflare.com"

        class FakeProcess:
            exited = False

            def poll(self):
                return 0 if self.exited else None

        process = FakeProcess()
        manager = TunnelManager(port=self.port, state_dir=self.tmp)
        manager._proc = process
        manager.state = "starting"
        process.exited = True
        process.stdout = io.StringIO(f"INF | {hostname} |\n")
        manager._read_output(process)
        self.assertIsNone(manager.candidate_url)
        self.assertIn("[unverified tunnel URL]", "\n".join(manager.status()["logTail"]),
                      "final current-process output is diagnostic even after exit")

        process.exited = False
        manager._proc = process
        with manager.lock:
            manager._set_candidate_unlocked(hostname, source_proc=process)
        entered = threading.Event()
        release = threading.Event()

        def slow_health(_request, timeout=10):
            entered.set()
            if not release.wait(timeout=3):
                raise TimeoutError("test probe timed out")
            return _mock_tunnel_health_response()

        with mock.patch("tunnel_manager.urllib.request.urlopen", side_effect=slow_health):
            worker = threading.Thread(target=manager._probe_once, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(2), "probe did not reach the mocked health route")
            process.exited = True
            release.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        status = manager.status()
        self.assertIsNone(status["publicUrl"])
        self.assertTrue(status["urlVerificationPending"])
        self.assertEqual(status["health"]["probes"], 0,
                         "a probe started by an exited process must be discarded")
        self.assertEqual(status["urlHistory"], [])
        self.assertNotIn(hostname, json.dumps(status))
        self.assertFalse(manager.state_path.exists())
        manager.stop()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestHashAndToolchain(unittest.TestCase):
    def test_fnv1a_exact_vectors(self):
        # Must match ArenaBridge.lua & jobs/drift_audit.lua test vectors bit-for-bit
        self.assertEqual(fnv1a_32("a"), 3826002220)
        self.assertEqual(fnv1a_hex("a"), "e40c292c")
        self.assertEqual(fnv1a_32("hello"), 1335831723)
        self.assertEqual(fnv1a_hex("hello"), "4f9f2cab")

    def test_every_self_stamped_module_agrees_on_the_version(self):
        """A version string is not feature evidence — but a stale one means two
        halves of the bridge were released apart. Everything that stamps itself
        must agree, including the changelog head and the plugin/mock pair."""
        import auth_core
        import bus_core
        import confirm_gate
        import telemetry
        import tunnel_manager
        from mcp_core import MCP_SERVER_VERSION
        import server as bridge_server

        stamped = {
            "server.VERSION": bridge_server.VERSION,
            "mcp_core.MCP_SERVER_VERSION": MCP_SERVER_VERSION,
            "confirm_gate.GATE_VERSION": confirm_gate.GATE_VERSION,
            "auth_core.AUTH_VERSION": auth_core.AUTH_VERSION,
            "bus_core.BUS_VERSION": bus_core.BUS_VERSION,
            "telemetry.TELEMETRY_VERSION": telemetry.TELEMETRY_VERSION,
            "tunnel_manager.TUNNEL_VERSION": tunnel_manager.TUNNEL_VERSION,
        }
        self.assertEqual(set(stamped.values()), {MCP_SERVER_VERSION}, str(stamped))

        changelog = (HERE / "CHANGELOG.md").read_text(encoding="utf-8")
        head = re.search(r"^## (\d+\.\d+\.\d+)", changelog, re.M)
        self.assertTrue(head, "CHANGELOG.md must open with a versioned entry")
        self.assertEqual(head.group(1), MCP_SERVER_VERSION)

        lua = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        lua_version = re.search(r'local PLUGIN_VERSION = "([0-9.]+)"', lua).group(1)
        import mock_studio
        self.assertEqual(mock_studio.PLUGIN_VERSION, lua_version,
                         "the mock must claim the plugin version it implements")
        # The mock registers itself with `pv=<plugin version>` exactly as the
        # plugin does, so /api/peers and the dashboard tell the same story.
        self.assertIn('"pv": PLUGIN_VERSION',
                      (HERE / "mock_studio.py").read_text(encoding="utf-8"))
        setup_text = (HERE / "setup.py").read_text(encoding="utf-8")
        self.assertIn(f"v{MCP_SERVER_VERSION}", setup_text)

    def test_luau_check_catches_syntax_and_undefined_globals(self):
        good = run_luau_check(code="local x = Vector3.new(1, 2, 3)\nreturn tostring(x)\n")
        self.assertTrue(good["ok"])

        bad_syntax = run_luau_check(code="local function broken(\nreturn 1\n")
        self.assertFalse(bad_syntax["ok"])
        self.assertFalse(bad_syntax["results"][0]["syntaxOk"])

        bad_global = run_luau_check(code="local function f()\n\treturn deletedHelperFunction(42)\nend\nreturn f\n")
        if bad_global["toolchainAvailable"]:
            self.assertFalse(bad_global["ok"])
            syms = [g["symbol"] for g in bad_global["results"][0]["undefinedGlobals"]]
            self.assertIn("deletedHelperFunction", syms)

    def test_arena_bridge_lua_passes_luau_check(self):
        res = run_luau_check(path=str(HERE / "ArenaBridge.lua"))
        self.assertTrue(res["ok"], msg=json.dumps(res, indent=2))
        self.assertEqual(res["results"][0]["unusedVariables"], [])


class TestV4RegressionFixtures(unittest.TestCase):
    def test_viewport_scaled_blit_accepts_fractional_ui_rectangles(self):
        dst = bytearray([0, 0, 0, 255] * 24 * 16)
        src = bytes([255, 80, 40, 255] * 4)
        _blit_scaled_rgba(dst, 24, 16, src, 2, 2, 3.25, 2.5, 10.5, 7.25)
        self.assertIn(bytes([255, 80, 40, 255]), [dst[i:i+4] for i in range(0, len(dst), 4)])

    def test_property_coercion_failures_are_explicit_in_plugin(self):
        source = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        self.assertIn("unsupported property coercion tag:", source)
        self.assertIn("unknown Enum item:", source)
        self.assertIn("Instance reference did not resolve:", source)
        self.assertIn("Color3 components must be finite normalized numbers", source)
        self.assertIn("One or more properties were not applied.", source)
        self.assertIn("ok = not anyFailed", source)
        self.assertIn("build transaction rolled back:", source)
        self.assertNotIn("parseHexColor(v) or Color3.new(1, 1, 1)", source)

    def test_viewport_renders_geometry_camera_and_hud(self):
        workspace = {"name": "Workspace", "className": "Workspace", "children": [{
            "name": "VisibleCrate", "className": "Part", "properties": {},
            "structuredProperties": {"Size": {"__t": "Vector3", "v": [8, 6, 8]}, "Position": {"__t": "Vector3", "v": [0, 3, 0]}, "Color": {"__t": "Color3", "v": [0.9, 0.2, 0.1]}, "Anchored": True},
        }]}
        a, ma = render_scene_png(workspace, width=480, height=270, include_hud=False, show_grid=False)
        b, mb = render_scene_png(workspace, width=480, height=270, explicit_cam_pos=(16, 12, 24), explicit_look_at=(0, 3, 0), include_hud=False, show_grid=False)
        from image_pipeline import decode_any_to_rgba
        wa, ha, pa = decode_any_to_rgba(a)
        self.assertEqual((wa, ha), (480, 270))
        self.assertGreater(ma["partsRendered"], 0)
        self.assertGreater(ma["facesRasterized"], 0)
        self.assertNotEqual(a, b)
        bg = pa[:4]
        self.assertGreater(sum(1 for i in range(0, len(pa), 4) if pa[i:i+4] != bg), 500)
        gui = [{"name": "HUD", "className": "ScreenGui", "structuredProperties": {"ResetOnSpawn": False}, "children": [{"name": "Panel", "className": "Frame", "structuredProperties": {"Size": {"__t": "UDim2", "v": [0, 140, 0, 80]}, "Position": {"__t": "UDim2", "v": [0, 12, 0, 16]}, "BackgroundColor3": {"__t": "Color3", "v": [0.1, 0.3, 0.8]}, "BackgroundTransparency": 0}}]}]
        _, mh = render_scene_png(workspace, gui_tree=gui, width=480, height=270, include_hud=True, show_grid=False)
        self.assertGreater(mh["hudElementsComposited"], 0)

    def test_ui_bounds_and_reset_property_are_read_from_typed_data(self):
        tree = [{"name": "Root", "className": "ScreenGui", "structuredProperties": {"ResetOnSpawn": False}, "children": [{"name": "Card", "className": "Frame", "structuredProperties": {"Position": {"__t": "UDim2", "v": [0, 0, 0, 0]}, "Size": {"__t": "UDim2", "v": [0, 140, 0, 126]}, "BackgroundTransparency": 0}}]}]
        report = audit_tree_on_viewport(tree, 640, 470, "desktop")
        card = next(e for e in report["elements"] if e["name"] == "Card")
        self.assertEqual(card["rect"], [0.0, 0.0, 140.0, 126.0])
        self.assertFalse(any(x["code"] == "reset_on_spawn_enabled" for x in report["issues"]))

    def test_missing_live_peer_fast_fails(self):
        state = BridgeState(state_dir=tempfile.mkdtemp(prefix="arena-state-"))
        client = BridgeClient(direct_dispatch=state.direct_dispatch)
        job = client.submit_job("inspect", {"path": "Workspace"}, wait=60, dm="edit")
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["reason"], "no_peer")

    def test_offline_renderer_accepts_exported_tree_without_peer(self):
        state = BridgeState(state_dir=tempfile.mkdtemp(prefix="arena-state-"))
        client = BridgeClient(direct_dispatch=state.direct_dispatch)
        tree = {"name": "Workspace", "className": "Workspace", "children": [{
            "name": "OfflinePart", "className": "Part", "structuredProperties": {
                "Size": {"__t": "Vector3", "v": [8, 4, 8]},
                "Position": {"__t": "Vector3", "v": [0, 2, 0]},
                "Color": {"__t": "Color3", "v": [0.2, 0.7, 0.3]},
            },
        }]}
        result = execute_tool(client, "render_offline", {"tree": tree, "width": 480, "height": 270})
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "exported_tree")
        self.assertGreater(result["facesRasterized"], 0)

    def test_live_ui_measurements_and_device_safe_area_are_reported(self):
        tree = [{
            "name": "RuntimeGui", "className": "ScreenGui",
            "structuredProperties": {
                "ScreenInsets": {"__t": "Enum", "v": "Enum.ScreenInsets.DeviceSafeInsets"},
                "DeviceSafeAreaInsets": [12, 24, 12, 18],
            },
            "children": [{
                "name": "Measured", "className": "Frame",
                "structuredProperties": {
                    "Position": {"__t": "UDim2", "v": [0, 0, 0, 0]},
                    "Size": {"__t": "UDim2", "v": [0, 100, 0, 50]},
                    "AbsolutePosition": {"__t": "Vector2", "v": [12, 24]},
                    "AbsoluteSize": {"__t": "Vector2", "v": [100, 50]},
                },
            }],
        }]
        report = run_multi_viewport_audit(tree, ["mobile"])
        self.assertEqual(report["measuredFrom"], "client")
        self.assertTrue(report["safeArea"][0]["safeAreaAware"])
        self.assertEqual(report["safeArea"][0]["insetsPx"], [12.0, 24.0, 12.0, 18.0])
        self.assertEqual(report["viewports"]["mobile"]["elements"][0]["rect"], [12.0, 24.0, 100.0, 50.0])

    def test_snapshots_persist_to_disk_and_reload(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(bridge_server, "SNAPSHOT_DIR", Path(folder)):
                first = BridgeState(state_dir=folder)
                saved = first.handle_snapshots({"action": "save", "label": "named-baseline", "root": "ServerStorage", "scripts": [{"path": "ServerStorage.A", "source": "return 1"}]})
                second = BridgeState(state_dir=folder)
                got = second.handle_snapshots({"action": "get", "id": saved["id"]})
                self.assertEqual(got["label"], "named-baseline")
                self.assertEqual(got["scripts"][0]["path"], "ServerStorage.A")
                self.assertTrue((Path(folder) / f"{saved['id']}.json.gz").is_file())

    def test_z_fighting_requires_real_overlap_and_collidable_surface(self):
        def part(name, pos, color, collide=True):
            return {"name": name, "className": "Part", "properties": {}, "structuredProperties": {"Size": [10, 1, 10], "Position": pos, "Anchored": True, "CanCollide": collide, "Color": color}}
        clean = {"name": "Workspace", "className": "Workspace", "children": [part("FarA", [0, 5, 0], [1, 0, 0]), part("FarB", [30, 5, 0], [0, 1, 0])]}
        self.assertFalse(any(x["code"] == "Z_FIGHTING_COPLANAR" for x in audit_3d_hierarchy(clean)["issues"]))
        overlap = {"name": "Workspace", "className": "Workspace", "children": [part("A", [0, 5, 0], [1, 0, 0]), part("B", [1, 5, 0], [0, 1, 0])]}
        self.assertTrue(any(x["code"] == "Z_FIGHTING_COPLANAR" for x in audit_3d_hierarchy(overlap)["issues"]))


def nested_suite_reason() -> str:
    """Why the two blocks that re-run this whole suite in a child are being skipped.

    `self_test` (the MCP tool) and `GET /api/self-test` each spawn
    `python3 -B test_bridge_mcp.py` and wait for it: ~100 s apiece, so ~200 s of the
    215 s full run is nested suite time. A child skips them so the recursion
    terminates; `--fast` skips them for the inner loop (P4-D6.3). Both still run in
    CI, where the full suite is the default. Returns "" when they should run.
    """
    if os.environ.get("ARENA_SELF_TEST_CHILD"):
        return "child of a nested self-test run"
    if os.environ.get("ARENA_FAST_SUITE"):
        return "--fast: nested self-test suite skipped"
    return ""


class TestSetupTokenRecovery(unittest.TestCase):
    def test_recovers_token_from_installed_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            plugins_folder = tmp_dir / "Plugins"
            token_path = tmp_dir / "bridge.token"
            orig_token_file = bridge_setup.TOKEN_FILE
            try:
                bridge_setup.TOKEN_FILE = token_path
                # First install writes a custom token into Plugins/ArenaBridge.lua
                bridge_setup.install_plugin("customsecret998877", 8077, explicit_dir=plugins_folder)
                self.assertFalse(token_path.exists())

                # Simulate fresh branch ZIP folder with NO bridge.token!
                recovered = bridge_setup.get_token(rotate=False, explicit_dir=plugins_folder)
                self.assertEqual(recovered, "customsecret998877")
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), "customsecret998877")

                # Verify .mcp.json writer preserves existing servers cleanly
                mcp_file = bridge_setup.write_mcp_config(tmp_dir, port=8077, read_only=False)
                parsed = json.loads(mcp_file.read_text(encoding="utf-8"))
                self.assertIn("roblox-studio", parsed["mcpServers"])
                # VS Code native dialect written alongside: typed stdio entry
                # that self-installs the Studio plugin on first launch.
                vscode_cfg = json.loads(
                    (tmp_dir / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
                vs_entry = vscode_cfg["servers"]["roblox-studio"]
                self.assertEqual(vs_entry["type"], "stdio")
                self.assertTrue(vs_entry["args"][0].endswith("mcp_server.py"))
                self.assertIn("--auto-install-plugin", vs_entry["args"])
                self.assertEqual(vs_entry["env"]["BRIDGE_URL"], "http://127.0.0.1:8077")
            finally:
                bridge_setup.TOKEN_FILE = orig_token_file


class TestEndToEndBridgeAndMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "test-secret-token-v3"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-e2e-state-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1",
            port=cls.port,
            token=cls.token,
            read_only=False,
            state_dir=cls.state_dir,
        )
        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(
            target=run_mock_loop,
            args=(cls.base_url, cls.token, cls.stop_mock),
            daemon=True,
        )
        cls.mock_thread.start()

        # Wait for mock Studio peer to register its first poll
        for _ in range(40):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.httpd.shutdown()

    def mcp_http(self, rpc_body, auth_mode="bearer", timeout: float = 30.0):
        data = json.dumps(rpc_body).encode("utf-8")
        url = f"{self.base_url}/mcp"
        headers = {"Content-Type": "application/json"}
        if auth_mode == "bearer":
            headers["Authorization"] = f"Bearer {self.token}"
        elif auth_mode == "header":
            headers["X-Arena-Token"] = self.token
        elif auth_mode == "query":
            url += f"?token={self.token}"
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None, dict(resp.headers)

    def call_tool(self, name: str, arguments: dict = None) -> dict:
        started = time.monotonic()
        passed = False
        req_timeout = max(30.0, float((arguments or {}).get("timeout") or 30.0) + 30.0)
        try:
            status, body, _ = self.mcp_http({
                "jsonrpc": "2.0",
                "id": f"call-{name}",
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }, timeout=req_timeout)
            self.assertEqual(status, 200)
            self.assertIn("result", body, msg=f"{name} -> {json.dumps(body)[:600]}")
            res = body["result"]
            self.assertFalse(res.get("isError"), msg=f"Tool {name} errored: {res}")
            passed = True
            return res["structuredContent"]
        finally:
            record_tool_metric(name, time.monotonic() - started, passed)

    def test_rejected_plugin_polls_are_counted_in_health(self):
        """A plugin polling with a wrong token 401s before record_poll, so
        no peer ever appears; the bridge must count those rejections
        (health.pluginAuth) where diagnose/dashboard can name the token
        mismatch, while bad-token hits on non-plugin routes stay out."""
        before = self.state.direct_dispatch("health", {})["pluginAuth"]["rejections"]
        bad_poll = urllib.request.Request(
            f"{self.base_url}/api/poll?peer=rejected-probe&dm=edit&place=P&placeId=1&wait=0&token=wrong-token")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(bad_poll, timeout=5)
        self.assertEqual(cm.exception.code, 401)
        health = self.state.direct_dispatch("health", {})
        self.assertEqual(health["pluginAuth"]["rejections"], before + 1)
        self.assertEqual(health["pluginAuth"]["lastStatus"], 401)
        self.assertEqual(health["pluginAuth"]["lastPath"], "/api/poll")
        self.assertNotIn("rejected-probe", {p["peerId"] for p in health["peers"]})
        bad_peers = urllib.request.Request(f"{self.base_url}/api/peers",
                                           headers={"Authorization": "Bearer wrong-token"})
        with self.assertRaises(urllib.error.HTTPError) as cm2:
            urllib.request.urlopen(bad_peers, timeout=5)
        self.assertEqual(cm2.exception.code, 401)
        self.assertEqual(self.state.direct_dispatch("health", {})["pluginAuth"]["rejections"], before + 1)

    def test_rejected_plugin_poll_fingerprints_are_named(self):
        """F1: a rejected poll's tf= fingerprint is recorded and compared
        against this bridge's own token fingerprint in pluginAuth; the
        rolling hash matches known vectors (the Lua mirror computes the
        same values in doubles); malformed tf values are dropped."""
        from auth_core import token_fingerprint
        self.assertEqual(token_fingerprint(""), "00001505")
        self.assertEqual(token_fingerprint("correct-secret"), "1f750db8")
        before = self.state.direct_dispatch("health", {})["pluginAuth"]["rejections"]
        bad_poll = urllib.request.Request(
            f"{self.base_url}/api/poll?peer=fp-probe&dm=edit&place=P&placeId=1&wait=0&token=wrong-token&tf=0123ABCD")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(bad_poll, timeout=5)
        self.assertEqual(cm.exception.code, 401)
        auth = self.state.direct_dispatch("health", {})["pluginAuth"]
        self.assertEqual(auth["lastPresentedFingerprint"], "0123abcd")
        self.assertEqual(auth["expectedFingerprint"], token_fingerprint(self.token))
        self.assertEqual(auth["fingerprintMatches"], False)
        garbage = urllib.request.Request(
            f"{self.base_url}/api/poll?peer=fp-probe&dm=edit&place=P&placeId=1&wait=0&token=wrong-token&tf=zz")
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(garbage, timeout=5)
        auth = self.state.direct_dispatch("health", {})["pluginAuth"]
        self.assertEqual(auth["lastPresentedFingerprint"], "0123abcd")
        self.assertEqual(auth["rejections"], before + 2)

    def test_async_self_test_task_starts_and_cancels(self):
        """F2: POST /api/self-test/start returns 202 + taskId (no held
        request); GET /api/tasks/<id> reports status; cancel is terminal
        and stops the suite child instead of waiting out the timeout;
        unknown tasks 404."""
        start_req = urllib.request.Request(
            f"{self.base_url}/api/self-test/start?smoke=0&timeout=600",
            data=b"", method="POST",
            headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(start_req, timeout=10) as resp:
            self.assertEqual(resp.status, 202)
            started = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(started["status"], "working")
        task_id = started["taskId"]

        def task_call(method, suffix=""):
            req = urllib.request.Request(
                f"{self.base_url}/api/tasks/{task_id}{suffix}",
                data=(b"" if method == "POST" else None), method=method,
                headers={"Authorization": f"Bearer {self.token}"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        code, view = task_call("GET")
        self.assertEqual(code, 200)
        self.assertIn(view["status"], ("working", "cancelled", "completed"))
        list_req = urllib.request.Request(
            f"{self.base_url}/api/tasks",
            headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(list_req, timeout=10) as resp:
            listing = json.loads(resp.read().decode("utf-8"))
        self.assertIn(task_id, {row["taskId"] for row in listing["tasks"]})
        code, view = task_call("POST", "/cancel")
        self.assertEqual(code, 200)
        self.assertEqual(view["status"], "cancelled")
        code, view = task_call("GET")
        self.assertEqual(view["status"], "cancelled")
        missing = urllib.request.Request(
            f"{self.base_url}/api/tasks/selftest-nope",
            headers={"Authorization": f"Bearer {self.token}"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(missing, timeout=5)
        self.assertEqual(cm.exception.code, 404)

    def test_ipv6_loopback_listener_answers_health(self):
        """The plugin polls http://localhost, which may resolve to ::1 first;
        the bridge's companion IPv6 listener answers there (skipped where
        the machine has no IPv6 loopback)."""
        import socket as _socket
        probe = _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM)
        try:
            probe.bind(("::1", 0))
        except OSError:
            self.skipTest("no IPv6 loopback on this machine")
        finally:
            probe.close()
        with urllib.request.urlopen(f"http://[::1]:{self.port}/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(body.get("ok"))

    def test_recording_round_trips_through_replay(self):
        """A2: the opt-in recorder captures queued/handed/result events with
        payloads and tokens stripped; replaying the recording against a
        fresh bridge + fake peers reproduces the handed kinds and the ok
        sequence."""
        import replay_session
        record_path = Path(tempfile.mkdtemp(prefix="arena-a2-")) / "session.jsonl"
        status = self.state.start_recording(record_path)
        self.assertTrue(status["enabled"])
        done_evt = None
        try:
            job, done_evt = self.state.enqueue_job(
                "selection", {"action": "get", "source": "SECRET_MARKER_123"},
                dm="edit", peer_id="a2-replay-peer")

            def fake_peer():
                deadline = time.time() + 15
                while time.time() < deadline and not done_evt.is_set():
                    try:
                        with urllib.request.urlopen(
                                f"{self.base_url}/api/poll?token={self.token}&peer=a2-replay-peer&dm=edit&wait=2&placeId=0",
                                timeout=10) as resp:
                            payload = json.loads(resp.read().decode("utf-8"))
                    except Exception:  # noqa: BLE001 - retry until the job lands
                        continue
                    claimed = payload.get("job")
                    if claimed:
                        body = urllib.request.Request(
                            f"{self.base_url}/api/result?token={self.token}",
                            data=json.dumps({"id": claimed["id"], "ok": True,
                                             "result": {}, "peerId": "a2-replay-peer",
                                             "dm": "edit"}).encode("utf-8"),
                            method="POST", headers={"Content-Type": "application/json"})
                        urllib.request.urlopen(body, timeout=10).read()
                        return

            peer_thread = threading.Thread(target=fake_peer, daemon=True)
            peer_thread.start()
            self.assertTrue(done_evt.wait(20))
            peer_thread.join(timeout=5)
        finally:
            stopped = self.state.stop_recording()
        self.assertTrue(stopped["stopped"])
        raw = record_path.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_MARKER_123", raw)
        self.assertNotIn(self.token, raw)
        events = replay_session.load_events(record_path)
        types_seen = [e.get("type") for e in events]
        self.assertIn("job_queued", types_seen)
        self.assertIn("job_handed", types_seen)
        self.assertIn("job_result", types_seen)
        result = replay_session.replay_events(events, speed=1000)
        self.assertTrue(result["ok"], result["mismatches"])
        self.assertEqual(result["jobs"], 1)
        self.assertEqual(result["handedKinds"], ["selection"])

    def test_client_abort_mid_response_neither_raises_nor_tracebacks(self):
        """Regression: ConnectionAbortedError escaped `_send` on Windows.

        A client that gives up on a long request (closing the dashboard
        tab during the minutes-long /api/self-test) aborts the socket;
        the bridge then dies writing the response. On Windows that is
        ConnectionAbortedError (WSAECONNABORTED 10053), a sibling of
        ConnectionResetError — the old
        `except (BrokenPipeError, ConnectionResetError)` missed it and
        socketserver dumped a full traceback per abort. `_send` must
        swallow it, and `handle_error` must stay quiet for disconnects
        while still reporting genuine handler bugs.
        """
        import io
        from contextlib import redirect_stderr

        handler_cls = bridge_server.make_http_handler(self.state)
        handler = handler_cls.__new__(handler_cls)
        handler.headers = {}
        handler.path = "/api/health"
        handler.request_version = "HTTP/1.1"
        handler._headers_buffer = []
        handler.close_connection = True
        handler.requestline = "GET /api/health HTTP/1.1"
        handler.client_address = ("127.0.0.1", 65000)

        class _AbortiveWfile:
            def write(self, _data):
                raise ConnectionAbortedError(10053, "An established connection was aborted")

        handler.wfile = _AbortiveWfile()
        handler._send(200, {"ok": True})  # must not raise

        for exc in (ConnectionAbortedError(10053, "aborted"),
                    ConnectionResetError(10054, "reset by peer"),
                    BrokenPipeError(32, "broken pipe")):
            try:
                raise exc
            except OSError:
                buf = io.StringIO()
                with redirect_stderr(buf):
                    self.httpd.handle_error(None, ("127.0.0.1", 65000))
            self.assertEqual(buf.getvalue(), "", f"disconnect traceback leaked for {exc!r}")
        try:
            raise ValueError("boom")
        except ValueError:
            buf = io.StringIO()
            with redirect_stderr(buf):
                self.httpd.handle_error(None, ("127.0.0.1", 65000))
        self.assertIn("ValueError: boom", buf.getvalue())
        # And the live server is still serving afterwards.
        with urllib.request.urlopen(f"{self.base_url}/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def test_01_streamable_http_handshake_notifications_batches_and_auth(self):
        # Unauthorized without token -> 401
        req = urllib.request.Request(
            f"{self.base_url}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        # Initialize handshake
        st, init_resp, hdrs = self.mcp_http({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "unit-test", "version": "1.0"}},
        })
        self.assertEqual(st, 200)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("Mcp-Session-Id", hdrs)

        # Notification returns HTTP 202 Accepted with empty body
        st_n, body_n, _ = self.mcp_http({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(st_n, 202)
        self.assertIsNone(body_n)

        # Tools list returns every annotated tool
        _, list_resp, _ = self.mcp_http({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, auth_mode="header")
        tools = list_resp["result"]["tools"]
        self.assertEqual(len(tools), len(TOOL_SPECS))
        self.assertEqual(len(tools), len(TOOL_SPECS))
        _, unknown_arg, _ = self.mcp_http({"jsonrpc": "2.0", "id": "unknown-arg", "method": "tools/call", "params": {"name": "browse_kit", "arguments": {"typo": True}}})
        self.assertEqual(unknown_arg["error"]["code"], -32602)
        self.assertIn("Unknown parameter", unknown_arg["error"]["message"])
        for t in tools:
            self.assertIn("annotations", t)
            self.assertIn("readOnlyHint", t["annotations"])

        # Dashboard/API self-test route includes the registered-tool matrix.
        if not nested_suite_reason():
            self_test_req = urllib.request.Request(f"{self.base_url}/api/self-test", headers={"X-Arena-Token": self.token})
            # v6.5: the self-test also runs the sibling suites that carry the web
            # and mesh tools (they cannot run inside the Studio mock), so the call
            # legitimately takes ~2 minutes.
            with urllib.request.urlopen(self_test_req, timeout=300) as self_test_resp:
                self_test_api = json.loads(self_test_resp.read().decode("utf-8"))
            self.assertTrue(self_test_api["ok"], msg=self_test_api["humanTable"])
            self.assertEqual(len(self_test_api["toolMatrix"]), len(TOOL_SPECS))
            self.assertTrue(all("durationSec" in row for row in self_test_api["toolMatrix"]))
            self.assertTrue(all(row["calls"] > 0 for row in self_test_api["toolMatrix"] if row["status"] in ("pass", "fail")))
            self.assertTrue(all(row["status"] in ("pass", "fail", "not_measured") for row in self_test_api["toolMatrix"]))

        # v6.1.0 (P0-S2): a credential in a query string is refused everywhere
        # except the SSE stream, so `?token=` on /mcp no longer authenticates —
        # it used to be one of the accepted auth modes and leaked into proxy and
        # access logs. The batch itself is header-authenticated.
        batch = [
            {"jsonrpc": "2.0", "id": "b1", "method": "ping"},
            {"jsonrpc": "2.0", "id": "b2", "method": "resources/list"},
            {"jsonrpc": "2.0", "id": "b3", "method": "prompts/list"},
        ]
        with self.assertRaises(urllib.error.HTTPError) as query_auth:
            self.mcp_http(batch, auth_mode="query")
        self.assertEqual(query_auth.exception.code, 401)

        # JSON-RPC batch call works cleanly
        st_b, batch_resp, _ = self.mcp_http(batch)
        self.assertEqual(st_b, 200)
        self.assertEqual(len(batch_resp), 3)
        # Unpaginated, so the whole catalogue comes back in one call. Compared against
        # RESOURCES rather than a literal: this asserts the transport, and the literal count
        # is `tools/emit_facts.py --check`'s job against the docs.
        listed_uris = [r["uri"] for r in batch_resp[1]["result"]["resources"]]
        self.assertEqual(len(listed_uris), len(RESOURCES))
        self.assertEqual(listed_uris, [r["uri"] for r in RESOURCES])
        self.assertIn("mcp://kit/integrity", listed_uris)
        self.assertIn("mcp://bridge/policy", listed_uris)
        self.assertEqual(len(batch_resp[2]["result"]["prompts"]), len(PROMPTS))

    def test_02_all_core_studio_tools_end_to_end(self):
        # 0. v5 bridge-level tools (no Studio peer required)
        reg = self.call_tool("agent_bus", {"action": "register", "name": "pytest-agent", "role": "qa"})
        self.assertTrue(reg["online"])
        posted = self.call_tool("agent_bus", {"action": "post", "agentId": reg["id"], "subject": "test", "body": "hello bus"})
        self.assertTrue(posted["id"].startswith("msg-"))
        task = self.call_tool("agent_bus", {"action": "task_create", "title": "v5 smoke", "agentId": reg["id"], "priority": "high"})
        self.assertEqual(task["status"], "todo")
        claimed = self.call_tool("agent_bus", {"action": "task_claim", "taskId": task["id"], "agentId": reg["id"]})
        self.assertEqual(claimed["status"], "in_progress")
        done = self.call_tool("agent_bus", {"action": "task_complete", "taskId": task["id"], "agentId": reg["id"], "result": "ok"})
        self.assertEqual(done["status"], "done")
        ops = self.call_tool("bridge_ops", {"action": "status"})
        self.assertEqual(ops["version"], "8.6.5")
        self.assertIn("tunnel", ops)
        metrics = self.call_tool("bridge_ops", {"action": "metrics"})
        self.assertIn("counters", metrics)
        verify = self.call_tool("bridge_ops", {"action": "audit_verify"})
        self.assertTrue(verify["ok"])
        fleet = self.call_tool("studio_fleet", {"action": "list"})
        self.assertGreaterEqual(fleet["count"], 1)
        self.assertTrue(fleet["studios"][0]["defaultTarget"])
        relabelled = self.call_tool("studio_fleet", {"action": "label", "peerId": fleet["studios"][0]["peerId"],
                                                     "label": "Primary Edit"})
        self.assertEqual(relabelled["label"], "Primary Edit")

        # 1. Session & Peers
        st = self.call_tool("get_studio_state")
        self.assertTrue(st["studioConnected"])
        peers = self.call_tool("list_studios")
        self.assertGreaterEqual(peers["onlineCount"], 1)
        ping = self.call_tool("ping_studio")
        self.assertEqual(ping["pluginVersion"], "8.6.5")

        # 2. Survey, Inspect, Search, Properties, Compare
        survey = self.call_tool("survey_place", {"includeSource": True})
        self.assertGreaterEqual(survey["totals"]["scripts"], 2)

        insp = self.call_tool("inspect_instance", {"path": "Workspace.Door", "depth": 2, "descendantSummary": True})
        self.assertEqual(insp["attributes"]["Locked"], True)
        self.assertIn("Interactable", insp["tags"])

        srch = self.call_tool("search_game_tree", {"isA": "LuaSourceContainer"})
        self.assertGreaterEqual(srch["count"], 2)

        props = self.call_tool("get_properties", {"paths": ["Workspace.Baseplate"]})
        self.assertEqual(props["count"], 1)

        # 3. Script CRUD, Line Slicing, Optimistic Hash Lock, Multi-Edit, Grep, Search, Replace, Fresh Require
        read1 = self.call_tool("script_read", {
            "path": "ServerScriptService.GameSystems.Config",
            "startLine": 1,
            "endLine": 3,
            "withLineNumbers": True,
        })
        self.assertIn("1 |", read1["source"])
        orig_hash = read1["hash"]

        # Stale hash lock must reject cleanly
        _, bad_hash_resp, _ = self.mcp_http({
            "jsonrpc": "2.0",
            "id": "stale-check",
            "method": "tools/call",
            "params": {
                "name": "multi_edit",
                "arguments": {
                    "path": "ServerScriptService.GameSystems.Config",
                    "expectedHash": "00000000",
                    "edits": [{"oldText": "DebugHud = true", "newText": "DebugHud = false"}],
                },
            },
        })
        self.assertTrue(bad_hash_resp["result"]["isError"])

        # Valid atomic multi_edit with expectedHash + syntax check
        edit_res = self.call_tool("multi_edit", {
            "path": "ServerScriptService.GameSystems.Config",
            "expectedHash": orig_hash,
            "replaceInstance": True,
            "edits": [{"oldText": "DebugHud = true", "newText": "DebugHud = false"}],
        })
        self.assertEqual(edit_res["editsApplied"], 1)
        self.assertNotEqual(edit_res["hash"], orig_hash)

        grep_res = self.call_tool("script_grep", {"pattern": "DebugHud = false"})
        self.assertEqual(grep_res["count"], 1)

        ssearch_res = self.call_tool("script_search", {"query": "cfg"})
        self.assertGreaterEqual(len(ssearch_res["matches"]), 0)

        batch_read = self.call_tool("read_scripts_batch", {"paths": ["ServerScriptService.GameSystems.Config"]})
        self.assertIn("DebugHud = false", batch_read["scripts"][0]["source"])

        fresh = self.call_tool("require_fresh", {"path": "ServerScriptService.GameSystems.Config"})
        self.assertEqual(fresh["value"]["freshHash"], edit_res["hash"])

        open_res = self.call_tool("open_script_in_editor", {"path": "ServerScriptService.GameSystems.Config", "line": 2})
        self.assertEqual(open_res["opened"], "ServerScriptService.GameSystems.Config")

        # 4. Find & Replace dry-run + live auto-snapshot + snapshot restore
        dry_rep = self.call_tool("find_and_replace_scripts", {
            "find": "MoveSpeed = 16.0",
            "replace": "MoveSpeed = 24.0",
            "root": "ServerScriptService.GameSystems",
            "dryRun": True,
        })
        self.assertEqual(dry_rep["totalReplacements"], 1)

        live_rep = self.call_tool("find_and_replace_scripts", {
            "find": "MoveSpeed = 16.0",
            "replace": "MoveSpeed = 24.0",
            "root": "ServerScriptService.GameSystems",
            "dryRun": False,
        })
        self.assertIn("snapshotId", live_rep)

        # Restore pre-replace snapshot!
        restored = self.call_tool("manage_snapshots", {"action": "restore", "snapshotId": live_rep["snapshotId"]})
        self.assertGreaterEqual(restored["restoredCount"], 1)
        after_restore = self.call_tool("script_read", {"path": "ServerScriptService.GameSystems.Config"})
        self.assertIn("MoveSpeed = 16.0", after_restore["source"])

        # 5. Build Tree, Clone Grid, Set/Mass-Set Properties, Reparent/Rename, Compare, Undo/Redo, Delete
        built = self.call_tool("build_tree", {
            "parent": "Workspace",
            "tree": [{
                "name": "Lamp",
                "className": "Part",
                "replaceExisting": True,
                "properties": {"Position": [0, 5, 0], "Anchored": True},
                "attributes": {"BrightnessLevel": 3},
                "tags": ["LightSource"],
            }],
        })
        self.assertEqual(built["created"], ["Workspace.Lamp"])

        clones = self.call_tool("clone_instance", {
            "path": "Workspace.Lamp",
            "newName": "Lamp_{i}",
            "count": 3,
            "offset": [10, 0, 0],
        })
        self.assertEqual(clones["count"], 3)

        cmp_res = self.call_tool("compare_instances", {"pathA": "Workspace.Lamp_1", "pathB": "Workspace.Lamp_2"})
        self.assertTrue(len(cmp_res["propertyDiffs"]) >= 1)

        self.call_tool("set_properties", {"path": "Workspace.Lamp_1", "properties": {"Material": "Neon"}})
        self.call_tool("mass_set_properties", {
            "paths": ["Workspace.Lamp_1", "Workspace.Lamp_2"],
            "relative": {"Position": [0, 2, 0]},
        })
        self.call_tool("reparent_or_rename", {
            "paths": ["Workspace.Lamp_3"],
            "newName": "Lamp_End",
        })

        # Attributes & Tags CRUD
        attr_set = self.call_tool("manage_attributes", {
            "action": "set",
            "paths": ["Workspace.Lamp_End"],
            "attributes": {"Voltage": 220},
        })
        self.assertEqual(attr_set["results"][0]["attributes"]["Voltage"], 220)

        tag_add = self.call_tool("manage_tags", {
            "action": "add",
            "paths": ["Workspace.Lamp_End"],
            "tags": ["SpecialLamp"],
        })
        self.assertIn("SpecialLamp", tag_add["results"][0]["tags"])
        tagged = self.call_tool("manage_tags", {"action": "find_tagged", "tag": "SpecialLamp"})
        self.assertEqual(tagged["total"], 1)

        # Selection, Camera, Terrain, Asset Insertion (script stripping only)
        sel = self.call_tool("manage_selection", {"action": "set", "paths": ["Workspace.Lamp_End"]})
        self.assertEqual(sel["count"], 1)
        cam = self.call_tool("manage_camera", {"action": "set", "position": [10, 20, 30], "lookAt": [0, 5, 0], "fov": 75})
        self.assertEqual(cam["fov"], 75.0)
        terr = self.call_tool("edit_terrain", {"action": "fill_block", "material": "Rock", "position": [0, -4, 0], "size": [16, 4, 16]})
        self.assertEqual(terr["material"], "Rock")
        asset = self.call_tool("insert_asset", {"assetId": 999888, "parent": "Workspace", "stripScripts": True})
        self.assertTrue(asset["scriptsStripped"])
        self.assertEqual(asset["embeddedScriptsFound"], 1)

        # Delete & Undo restores deleted instance!
        self.call_tool("delete_instance", {"paths": ["Workspace.Lamp_End"]})
        self.call_tool("undo_redo", {"action": "undo", "steps": 1})
        restored_lamp = self.call_tool("inspect_instance", {"path": "Workspace.Lamp_End", "depth": 0})
        self.assertEqual(restored_lamp["name"], "Lamp_End")

        # 6. Automated Playtest Scenario (spawns simulated Server + Client peers, runs evals, stops cleanly)
        scen = self.call_tool("run_playtest_scenario", {
            "mode": "play",
            "warmupSeconds": 0.2,
            "serverCode": "return {serverOk = true}",
            "clientCode": "return {clientOk = true}",
            "consoleLimit": 1,
        })
        self.assertTrue(scen["ok"])
        self.assertTrue(scen["sessionSurvived"])
        self.assertTrue(scen["clientRouteReady"])
        self.assertLessEqual(scen["consoleCount"], 1)
        self.assertEqual(scen["serverResult"]["dm"], "server")
        self.assertEqual(scen["clientResult"]["dm"], "client")

        # 7. Generic Local Package Sync (`src/` -> `ServerScriptService.App`) + Zero-Drift Verification!
        with tempfile.TemporaryDirectory() as src_tmp, tempfile.TemporaryDirectory() as pulled_dir:
            src_root = Path(src_tmp)
            (src_root / "Shared").mkdir(parents=True)
            (src_root / "Boot.server.lua").write_text("print('Booting generic game server')\n", encoding="utf-8")
            (src_root / "Hud.client.lua").write_text("print('Booting client HUD')\n", encoding="utf-8")
            (src_root / "Shared" / "Settings.lua").write_text(
                "return {\n\tMaxPlayers = 12,\n\tRoundSeconds = 180,\n}\n",
                encoding="utf-8",
            )

            push_res = self.call_tool("drift_and_sync", {
                "mode": "push",
                "localDir": str(src_root),
                "studioRoot": "ServerScriptService.App",
            })
            self.assertEqual(push_res["pushedScripts"], 3)

            drift_after = self.call_tool("drift_and_sync", {
                "mode": "check",
                "localDir": str(src_root),
                "studioRoot": "ServerScriptService.App",
            })
            self.assertTrue(drift_after["inSync"], msg=json.dumps(drift_after, indent=2))
            self.assertEqual(drift_after["modifiedCount"], 0)
            self.assertEqual(drift_after["localOnlyCount"], 0)
            self.assertEqual(drift_after["studioOnlyCount"], 0)

            pull_res = self.call_tool("drift_and_sync", {
                "mode": "pull",
                "localDir": pulled_dir,
                "studioRoot": "ServerScriptService.App",
            })
            self.assertEqual(pull_res["filesWritten"], 3)
            pull_drift = self.call_tool("drift_and_sync", {
                "mode": "check",
                "localDir": pulled_dir,
                "studioRoot": "ServerScriptService.App",
            })
            self.assertTrue(pull_drift["inSync"])

        # Resources read check + Control Center HTML + /api/local-boot + /api/agent-guide
        _, res_read, _ = self.mcp_http({
            "jsonrpc": "2.0",
            "id": "r1",
            "method": "resources/read",
            "params": {"uri": "studio://scripts/ServerScriptService.App.Shared.Settings"},
        })
        self.assertIn("RoundSeconds = 180", res_read["result"]["contents"][0]["text"])

        with urllib.request.urlopen(f"{self.base_url}/", timeout=5) as dash_resp:
            dash_html = dash_resp.read().decode("utf-8")
            self.assertIn('aria-label="Control Center sections"', dash_html)
            for nav_id, label in (("nav-prompts", "Handoff"),
                                  ("nav-commands", "MCP Setup"),
                                  ("nav-tips", "Tips")):
                self.assertIn(f'id="{nav_id}"', dash_html)
                self.assertIn(f">{label}</button>", dash_html)

        # v6.1.0 (P0-S2): the boot payload is still served to an unauthenticated
        # local page (so the dashboard can render and ask for a token), but the
        # owner credential is only disclosed to an admin caller.
        with urllib.request.urlopen(f"{self.base_url}/api/local-boot", timeout=5) as boot_resp:
            boot_data = json.loads(boot_resp.read().decode("utf-8"))
            self.assertTrue(boot_data["local"])
            self.assertEqual(boot_data["token"], "")
            self.assertTrue(boot_data["tokenWithheld"])
            self.assertEqual(len(boot_data["tools"]), len(TOOL_SPECS))
        boot_req = urllib.request.Request(
            f"{self.base_url}/api/local-boot",
            headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(boot_req, timeout=5) as boot_resp2:
            self.assertEqual(json.loads(boot_resp2.read().decode("utf-8"))["token"], self.token)

        with urllib.request.urlopen(f"{self.base_url}/api/agent-guide", timeout=5) as guide_resp:
            guide_data = json.loads(guide_resp.read().decode("utf-8"))
            self.assertEqual(guide_data["toolCounts"]["total"], len(TOOL_SPECS))
            self.assertGreaterEqual(len(guide_data["keyTips"]), 5)

        # 8. Direct Image/Audio Import, expanded asset catalog, 3D tools and bounded kit browsing
        diagnostics = self.call_tool("diagnose_connection", {})
        self.assertEqual(diagnostics["status"], "connected")
        self.assertGreater(diagnostics["peers"]["online"], 0)
        self.assertNotIn(self.token, json.dumps(diagnostics))
        doctor = subprocess.run([sys.executable, str(HERE / "arena_studio.py"), "doctor"], env=dict(os.environ, BRIDGE_URL=self.base_url, BRIDGE_TOKEN=self.token), capture_output=True, text=True, timeout=10)
        self.assertEqual(doctor.returncode, 0)
        self.assertIn("Overall: connected", doctor.stdout)
        self.assertIn("localPrerequisites: healthy", doctor.stdout)
        self.assertNotIn(self.token, doctor.stdout + doctor.stderr)
        catalog = self.call_tool("search_tools", {"query": "performance", "readOnlyOnly": True})
        self.assertEqual(catalog["results"][0]["name"], "perf_audit")
        ranged = self.call_tool("skill_references", {"name": "roblox-lessons", "action": "read", "path": "references/ui.md", "startLine": 1, "endLine": 2})
        self.assertEqual(ranged["lineRange"]["end"], 2)
        onboarding = self.call_tool("audit_onboarding_plan", {"milestones": [{"id": "first", "objective": "Try", "completionEvidence": "Server", "recovery": "Retry"}]})
        self.assertTrue(onboarding["ok"])
        localization = self.call_tool("audit_localization", {"entries": [{"key": "welcome", "source": "Hello {player}", "translations": {"fr": "Salut {player}"}}], "locales": ["fr"]})
        self.assertTrue(localization["ok"])
        self.assertEqual(localization["entriesChecked"], 1)
        csv_localization = self.call_tool("audit_localization", {
            "csvText": "Source,Key,fr\nHello,welcome,Salut\n", "locales": ["fr"],
        })
        self.assertTrue(csv_localization["ok"], csv_localization.get("issues"))
        self.assertEqual(csv_localization["inputFormat"], "roblox-cloud-localization-csv")
        formatted = self.call_tool("audit_localization", {"entries": [{"key": "score", "source": "{1:num}", "translations": {"fr": "{1:int}"}}], "locales": ["fr"]})
        self.assertEqual(formatted["issues"][0]["code"], "format_mismatch")
        mixed_types = self.call_tool("audit_localization", {
            "entries": [{"key": "mixed", "source": "{amount:num} {place:translate}",
                         "translations": {"fr": "{place:translate} {amount:num}"}}],
            "locales": ["fr"],
        })
        self.assertEqual([issue["code"] for issue in mixed_types["issues"]], [
            "mixed_parameter_types", "mixed_parameter_types",
        ])
        _, invalid_localization, _ = self.mcp_http({"jsonrpc": "2.0", "id": "invalid-localization", "method": "tools/call", "params": {"name": "audit_localization", "arguments": {"entries": [{"key": "bad", "source": "Hello", "translations": {"fr": 42}}], "locales": ["fr"]}}})
        self.assertTrue(invalid_localization["result"].get("isError"))
        skills = self.call_tool("search_skills", {"query": "stud ui", "limit": 2})
        ref_search = self.call_tool("search_skills", {"query": "TextScaled", "includeReferences": True, "limit": 100})
        lessons = next(item for item in ref_search["results"] if item["name"] == "roblox-lessons")
        self.assertTrue(any(item["path"] == "references/ui.md" for item in lessons["matchedReferences"]))
        self.assertTrue(ref_search["referenceSearch"]["complete"])
        self.assertEqual(skills["results"][0]["name"], "roblox-stud-ui-design")
        self.assertIsNotNone(skills["nextCursor"])
        natural = self.call_tool("search_skills", {"query": "how do I handle a failed datastore load"})
        self.assertEqual(natural["results"][0]["name"], "roblox-data-reliability")
        self.assertNotIn("how", natural["results"][0]["matchedTerms"])

        loaded = self.call_tool("apply_skill", {"name": skills["results"][0]["name"]})
        self.assertIn("StudUI", loaded["instructions"])
        self.assertIn("No persistent", loaded["application"])
        refs = self.call_tool("skill_references", {"name": "roblox-stud-ui-design", "limit": 2})
        self.assertTrue(refs["items"])
        ref = self.call_tool("skill_references", {"name": "roblox-stud-ui-design", "action": "read", "path": refs["items"][0]["path"]})
        self.assertTrue(ref["content"])


        kit_summary = self.call_tool("browse_kit", {})
        self.assertEqual(kit_summary["format"], "summary")
        self.assertNotIn("images", kit_summary)
        self.assertGreaterEqual(kit_summary["counts"]["images"], 400)
        image_page = self.call_tool("browse_kit", {"section": "images", "cursor": 0, "limit": 10})
        self.assertEqual(len(image_page["items"]), 10)
        self.assertTrue(image_page["hasMore"])
        self.assertTrue(all(item.get("license") == "CC0-1.0" for item in image_page["items"]))
        self.assertTrue(all(item.get("provenance") for item in image_page["items"]))
        asset_lock = json.loads((HERE.parent / "roblox-kit" / "assets" / "asset-lock.json").read_text(encoding="utf-8"))
        image_relpaths = [asset.get("relPath") for asset in asset_lock.get("images", {}).values() if asset.get("relPath")]
        self.assertEqual(len(image_relpaths), len(set(image_relpaths)), "Assets.lua index must not silently alias duplicate basenames")
        kit_all = self.call_tool("browse_kit", {"category": "all", "format": "full"})
        self.assertGreaterEqual(len(kit_all["skills"]), 16)
        self.assertGreaterEqual(len(kit_all["modules"]), 18)
        self.assertGreaterEqual(len(kit_all["systems"]), 14)
        self.assertGreaterEqual(len(kit_all["models"]), 20)
        self.assertGreaterEqual(len(kit_all["audio"]), 45)
        self.assertGreaterEqual(len(kit_all["templates"]), 6)
        self.assertGreaterEqual(len(kit_all["prefabs"]), 20)
        self.assertGreaterEqual(len(kit_all["images"]), 400)
        self.assertEqual(kit_all["cloudIconsCount"], 4811)

        icon_search = self.call_tool("search_cloud_icons", {"query": "shopping cart", "limit": 10})
        self.assertEqual(icon_search["totalCatalogIcons"], 4811)
        self.assertGreaterEqual(icon_search["returnedCount"], 1)
        self.assertTrue(icon_search["icons"][0]["uri"].startswith("rbxassetid://"))

        lucide_search = self.call_tool("search_cloud_icons", {"query": "shield", "pack": "lucide_fill", "limit": 10})
        self.assertGreaterEqual(lucide_search["returnedCount"], 1)
        self.assertEqual(lucide_search["icons"][0]["pack"], "lucide_fill")
        egg_search = self.call_tool("search_cloud_icons", {"query": "egg", "pack": "stud", "limit": 10})
        self.assertGreaterEqual(egg_search["returnedCount"], 1)
        self.assertGreaterEqual(len(egg_search["icons"][0]["variants"]), 1)

        # Multimodal 3D Viewport + HUD capture emits genuine MCP image/png content block!
        _, vp_raw, _ = self.mcp_http({
            "jsonrpc": "2.0",
            "id": "vp1",
            "method": "tools/call",
            "params": {"name": "capture_viewport", "arguments": {"preset": "perspective", "includeHud": True, "width": 480, "height": 270}},
        })
        vp_res = vp_raw["result"]
        self.assertFalse(vp_res["isError"])
        self.assertEqual(vp_res["content"][0]["type"], "image")
        self.assertEqual(vp_res["content"][0]["mimeType"], "image/png")
        import base64 as _b64_vp
        vp_png = _b64_vp.b64decode(vp_res["content"][0]["data"])
        self.assertEqual(vp_png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertGreaterEqual(vp_res["structuredContent"]["partsRendered"], 2)
        no_hud_default = self.call_tool("capture_viewport", {"width": 480, "height": 270, "returnInline": False})
        self.assertEqual(no_hud_default["hudElementsComposited"], 0)
        native = self.call_tool("capture_viewport", {"mode": "native"})
        self.assertFalse(native["ok"])
        self.assertEqual(native["reason"], "native_capture_unsafe")

        geometry = self.call_tool("export_geometry", {"path": "Workspace"})
        self.assertGreaterEqual(geometry["count"], 2)
        self.assertTrue(all(len(part["s"]) == 3 and len(part["r"]) == 9 for part in geometry["parts"]))
        offline = self.call_tool("render_offline", {"path": "Workspace", "width": 480, "height": 270, "camera": {"position": [20, 18, 26], "target": [0, 2, 0], "fov": 58}})
        self.assertEqual(offline["renderer"], "software_3d_hud_rasterizer")
        self.assertGreater(offline["facesRasterized"], 0)
        gui_shot = self.call_tool("screenshot_gui", {"path": "StarterGui", "width": 480, "height": 270})
        self.assertIn(gui_shot["measuredFrom"], ("derived", "client"))
        self.assertIn("safeArea", gui_shot)
        perf = self.call_tool("perf_audit", {"path": "Workspace"})
        self.assertGreaterEqual(perf["partCount"], 2)
        mesh_caps = self.call_tool("mesh_capabilities", {})
        self.assertEqual(mesh_caps["editableMesh"]["status"], "not_probed_by_mock")
        self.assertIn("Mock", mesh_caps["warnings"][0])
        caps = self.call_tool("playtest_capabilities", {})
        self.assertTrue(caps["ok"], msg=json.dumps(caps))
        self.assertTrue(caps["virtualInput"]["available"])
        self.assertTrue(caps["deviceSimulator"]["available"])
        self.assertTrue(caps["multiplayerTest"]["available"])
        self.assertEqual(caps["baselineVersions"]["VirtualInput"], "0.720")
        self.assertTrue(caps["studioVersion"])

        # Park the play state first: an earlier scenario may have left the
        # session alive (`keepAlive` defaults to true). With no playtest running,
        # input has nowhere to land and the bridge says so instead of returning a
        # green "delivered" it did not earn.
        self.call_tool("start_stop_play", {"action": "stop"})
        # `dm="edit"` pins the job to the Studio edit world, so a play peer left
        # over from an earlier scenario cannot answer it.
        refused = self.call_tool("simulate_input", {"steps": [{"action": "press", "key": "E"}],
                                                    "dm": "edit"})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["delivered"], 0)
        self.assertEqual(refused["steps"][0]["reason"], "not_playing")
        self.assertTrue(any("playtest" in w for w in refused["warnings"]), msg=json.dumps(refused["warnings"]))

        self.call_tool("start_stop_play", {"action": "start_play"})
        try:
            live = self.call_tool("simulate_input", {"steps": [
                {"action": "press", "key": "W"},
                {"action": "click", "target": "Workspace.Door"},
                {"action": "type", "text": "hello"},
                {"action": "drag", "from": [10, 10], "to": [90, 60]},
                {"action": "pinch", "from": [10, 10], "to": [90, 60]},
            ]})
            self.assertTrue(live["ok"], msg=json.dumps(live))
            self.assertEqual(live["delivered"], 4, msg=json.dumps(live["steps"]))
            self.assertEqual(live["errors"], 1, msg=json.dumps(live["steps"]))
            self.assertIn("pinch", live["steps"][4]["error"])
            self.assertEqual(live["steps"][1]["via"], "SendMouseButton")
            self.assertEqual(live["steps"][3]["pathPoints"], 8)
            self.assertTrue(live["viewport"]["width"])
        finally:
            self.call_tool("start_stop_play", {"action": "stop"})

        dev_status = self.call_tool("manage_device_simulator", {"action": "status"})
        self.assertEqual(dev_status["current"]["deviceId"], "default")
        self.assertFalse(dev_status["current"]["simulating"])
        unapplied = self.call_tool("manage_device_simulator", {"action": "set_orientation", "orientation": "Portrait"})
        self.assertFalse(unapplied["applied"])
        self.assertEqual(unapplied["reason"], "no_active_device")
        listed = self.call_tool("manage_device_simulator", {"action": "list"})
        self.assertIn("iPhone15Pro", [d["deviceId"] for d in listed["devices"]])
        applied = self.call_tool("manage_device_simulator", {"action": "set_device", "deviceId": "iPhone15Pro"})
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["current"]["resolution"], [1179, 2556])
        self.assertTrue(any("stays applied" in w for w in applied["warnings"]))
        overridden = self.call_tool("manage_device_simulator", {
            "action": "set", "orientation": "Portrait", "width": 800, "height": 600,
            "density": 160, "scalingMode": "ActualResolution",
        })
        self.assertEqual(overridden["current"]["orientation"], "Portrait")
        self.assertEqual(overridden["current"]["pixelDensity"], 160.0)
        unknown = self.call_tool("manage_device_simulator", {"action": "set_device", "deviceId": "NokiaN99"})
        self.assertEqual(unknown["reason"], "unknown_device")
        self.assertIn("iPhone15Pro", unknown["knownDevices"])
        profile = self.call_tool("manage_device_simulator", {"action": "create_profile", "profile": {
            "name": "Budget Phone", "width": 720, "height": 360, "pixelDensity": 160, "deviceForm": "Phone",
        }})
        self.assertEqual(profile["profile"]["Name"], "Budget Phone")
        self.assertTrue(profile["profile"]["IsCustom"])
        stopped = self.call_tool("manage_device_simulator", {"action": "stop"})
        self.assertTrue(stopped["stopped"])
        self.assertEqual(stopped["current"]["deviceId"], "default")

        self.call_tool("write_script", {"parent": "ServerStorage", "name": "ShopTests", "className": "ModuleScript",
                                        "source": "return { run = function(ctx) return { passed = 2, failed = 0 } end }"})
        scoped = self.call_tool("run_studio_tests", {"mode": "multiplayer", "players": 3,
                                                    "module": "ServerStorage.ShopTests", "collectClientLogs": True})
        self.assertTrue(scoped["ok"], msg=json.dumps(scoped))
        self.assertEqual(scoped["engineCall"], "StudioTestService:ExecuteMultiplayerTestAsync(3, args)")
        self.assertEqual(len(scoped["clientLogs"]), 3)
        self.assertGreaterEqual(scoped["passed"], 1)
        self.call_tool("delete_instance", {"paths": ["ServerStorage.ShopTests"]})
        bad_run = self.mcp_http({"jsonrpc": "2.0", "id": "tests-missing-module", "method": "tools/call",
                                 "params": {"name": "run_studio_tests",
                                            "arguments": {"mode": "run", "module": "ServerStorage.NotATest"}}})
        self.assertTrue(bad_run[1]["result"]["isError"])
        self.assertIn("test module not found", json.dumps(bad_run[1]["result"]))

        asset_search = self.call_tool("search_assets", {"query": "coin", "assetType": "image", "license": "CC0-1.0", "limit": 5})
        self.assertGreater(asset_search["totalMatches"], 0)
        self.assertTrue(all(item["license"] == "CC0-1.0" for item in asset_search["results"]))
        sky_search = self.call_tool("search_assets", {"assetType": "sky", "limit": 1})
        self.assertEqual(sky_search["results"][0]["thumbnailKind"], "equirectangular-panorama")
        self.assertIsNotNone(sky_search["nextCursor"])

        batch = self.call_tool("batch_write", {"files": [
            {"parent": "ServerStorage", "name": "BatchA", "className": "Script", "source": "return 1"},
            {"parent": "ServerStorage", "name": "BatchB", "className": "ModuleScript", "source": "return 2"},
        ]})
        self.assertEqual(batch["count"], 2)
        self.call_tool("delete_instance", {"paths": ["ServerStorage.BatchA", "ServerStorage.MissingScratch"]})
        probe = self.call_tool("probe", {"code": "return {ready=true}", "dm": "edit"})
        self.assertTrue(probe["ok"])
        peer_wait = self.call_tool("wait_for", {"peer": "edit", "condition": "peer_online", "timeout": 1})
        self.assertTrue(peer_wait["ok"])
        checked = self.call_tool("luau_check", {"code": "local value = 42\nreturn value"})
        self.assertTrue(checked["ok"])
        written = self.call_tool("write_script", {"parent": "ServerStorage", "name": "SelfTestScript", "className": "Script", "source": "return 'written'"})
        self.assertEqual(written["path"], "ServerStorage.SelfTestScript")
        self.assertIn("written", self.call_tool("script_read", {"path": "ServerStorage.SelfTestScript"})["source"])
        executed = self.call_tool("execute_luau", {"code": "return 'execute-ok'", "dm": "edit"})
        self.assertTrue(executed["ok"])
        console = self.call_tool("get_console_output", {"limit": 5, "source": "game", "dm": "edit"})
        self.assertLessEqual(len(console["lines"]), 5)
        self.call_tool("delete_instance", {"paths": ["ServerStorage.SelfTestScript"]})
        generated = self.call_tool("generate_procedural_image", {"preset": "icon_coin", "name": "self_test_transient", "width": 32, "height": 32, "saveToRepo": False})
        self.assertTrue(generated["ok"])
        sample_image = str(HERE.parent / "roblox-kit" / "assets" / "images" / "kenney_ui" / "blue_btn_depth_gloss.png")
        batched_images = self.call_tool("import_images_batch", {"files": [sample_image], "saveSubdir": "self_test", "syncAssetsModule": False})
        self.assertEqual(batched_images["importedCount"], 1)
        play_started = self.call_tool("start_stop_play", {"action": "start_run", "waitForPeer": True})
        self.assertTrue(play_started["started"])
        play_status = self.call_tool("start_stop_play", {"action": "status"})
        self.assertTrue(play_status["playtestActive"] or play_status["isRunning"])
        self.call_tool("start_stop_play", {"action": "stop"})
        stopped_scenario = self.call_tool("run_playtest_scenario", {"mode": "run", "warmupSeconds": 0.1, "keepAlive": False})
        self.assertTrue(stopped_scenario["ok"])
        self.assertTrue(stopped_scenario["sessionStopped"])
        self.assertFalse(stopped_scenario["sessionSurvived"])

        dungeon_res = self.call_tool("generate_dungeon_layout", {"seed": 2026, "roomCount": 7, "theme": "horror_mansion", "buildInStudio": False})
        self.assertTrue(dungeon_res["ok"])
        self.assertEqual(dungeon_res["roomCount"], 7)
        self.assertTrue(dungeon_res["allRoomsReachable"])

        mechanic_res = self.call_tool("build_gameplay_mechanic", {"mechanic": "horror-director", "installInStudio": False})
        self.assertTrue(mechanic_res["ok"])
        self.assertGreaterEqual(mechanic_res["scriptCount"], 3)

        atmo_res = self.call_tool("configure_atmosphere_fx", {"preset": "BloodMoon", "intensity": 1.15, "applyToStudio": False})
        self.assertTrue(atmo_res["ok"])
        self.assertEqual(atmo_res["preset"], "BloodMoon")

        synth_res = self.call_tool("synthesize_sound_effect", {"preset": "horror_heartbeat", "saveToRepo": False})
        self.assertTrue(synth_res["ok"])
        self.assertGreater(synth_res["bytes"], 1000)

        plg_res = self.call_tool("manage_plugin_and_playtest", {"action": "status"})
        self.assertTrue(plg_res["ok"])
        self.assertEqual(plg_res["bundledPluginVersion"], "8.6.5")
        self.assertTrue(plg_res["allPeersUpToDate"])
        self.assertIsNotNone(plg_res["livePluginTelemetry"])
        self.assertEqual(plg_res["livePluginTelemetry"]["pluginVersion"], "8.6.5")

        net_res = self.call_tool("audit_network_security", {
            "scripts": [{
                "path": "ServerScriptService.ShopServer",
                "source": "BuyRemote.OnServerEvent:Connect(function(player, itemId, price)\n\tplayer.Leaderstats.Gold.Value -= price\nend)\n",
            }],
            "includeStudio": False,
        })
        self.assertTrue(net_res["ok"])
        self.assertGreaterEqual(net_res["errorCount"], 1)
        self.assertLess(net_res["securityScore"], 100)

        with tempfile.TemporaryDirectory(prefix="arena-module-graph-e2e-") as module_dir:
            (Path(module_dir) / "Entry.lua").write_text("return true", encoding="utf-8")
            module_graph = self.call_tool("audit_luau_module_graph", {"localDir": module_dir})
        self.assertTrue(module_graph["coverage"]["complete"])
        self.assertEqual(module_graph["coverage"]["filesScanned"], 1)
        self.assertEqual(module_graph["summary"]["totalRequires"], 0)

        with tempfile.TemporaryDirectory(prefix="arena-api-compat-e2e-") as source_dir:
            (Path(source_dir) / "Legacy.lua").write_text("local elapsed = wait(0.1)", encoding="utf-8")
            api_audit = self.call_tool("audit_luau_api_compatibility", {"localDir": source_dir})
        self.assertTrue(api_audit["coverage"]["complete"])
        self.assertEqual(api_audit["summary"]["totalFindings"], 1)
        self.assertEqual(api_audit["findings"][0]["ruleId"], "RBXAPI001")

        import struct
        import wave
        with tempfile.TemporaryDirectory(prefix="arena-wav-quality-e2e-") as audio_dir:
            audio_path = Path(audio_dir) / "tone.wav"
            with wave.open(str(audio_path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(8000)
                output.writeframes(struct.pack("<hhh", 0, 1000, -1000))
            audio_audit = self.call_tool("audit_wav_quality", {"localDir": audio_dir})
        self.assertTrue(audio_audit["coverage"]["complete"])
        self.assertEqual(audio_audit["summary"]["totalFiles"], 1)
        self.assertEqual(audio_audit["files"][0]["metrics"]["sampleRate"], 8000)

        from image_pipeline import encode_png_rgba
        with tempfile.TemporaryDirectory(prefix="arena-png-audit-e2e-") as image_dir:
            image_path = Path(image_dir) / "tiny.png"
            image_path.write_bytes(encode_png_rgba(2, 2, bytes([255, 0, 0, 255] * 4)))
            png_audit = self.call_tool("audit_png_assets", {"localDir": image_dir})
        self.assertTrue(png_audit["coverage"]["complete"])
        self.assertEqual(png_audit["summary"]["totalFiles"], 1)
        self.assertEqual(png_audit["files"][0]["metrics"]["pixelCount"], 4)

        with tempfile.TemporaryDirectory(prefix="arena-datastore-audit-e2e-") as source_dir:
            (Path(source_dir) / "Save.server.lua").write_text(
                'local store = DataStoreService:GetDataStore("Fixture")\nstore:GetAsync("key")\n',
                encoding="utf-8",
            )
            datastore_audit = self.call_tool("audit_datastore_safety", {"localDir": source_dir})
        self.assertTrue(datastore_audit["coverage"]["complete"])
        self.assertEqual(datastore_audit["coverage"]["callsAnalyzed"], 1)
        self.assertEqual(datastore_audit["summary"]["findingsByRule"]["RBXDS001"], 1)

        cut_res = self.call_tool("build_cutscene_sequence", {"preset": "boss_awakening", "buildInStudio": True})
        self.assertTrue(cut_res["ok"])
        self.assertEqual(cut_res["keyframeCount"], 3)
        self.assertTrue(cut_res["builtInStudio"])

        theme_res = self.call_tool("generate_ui_theme_pack", {"theme": "HorrorBloodMoon", "installInStudio": True})
        self.assertTrue(theme_res["ok"])
        self.assertTrue(theme_res["installedInStudio"])

        web_ui_res = self.call_tool("import_ui_from_web", {
            "html": '<div class="bg-slate-900 rounded-xl p-3 flex"><h2>ARCANE HUD — LEVEL 5</h2><button>[Q] DASH</button></div>',
            "guiName": "WebHudImported",
            "deSlop": True,
            "installInStudio": True,
        })
        self.assertTrue(web_ui_res["ok"])
        self.assertTrue(web_ui_res["installedInStudio"])
        self.assertGreaterEqual(web_ui_res["slopArtifactsFixed"], 1)

        # The Designer uses the same real HTTP/MCP/build/image-job path, while
        # the existing Web importer remains a separate tool and route.
        designer_generated = self.call_tool("ui_designer", {
            "action": "generate", "prompt": "A neon shop screen with a coin reward", "save": True,
        })
        designer_document = designer_generated["document"]
        designer_send = self.call_tool("ui_designer", {
            "action": "send", "documentId": designer_document["id"], "parent": "StarterGui",
        })
        self.assertTrue(designer_send["ok"])
        self.assertTrue(designer_send["buildSucceeded"])
        self.assertTrue(designer_send["installedInStudio"])
        self.assertEqual(designer_send["rasterizedApplied"], designer_send["rasterizedCount"])
        self.assertGreater(designer_send["rasterizedCount"], 0)
        self.assertFalse(designer_send["rasterizationFailures"])
        self.assertTrue(all(
            image["result"].get("studioApplied", {}).get("appliedTo")
            for image in designer_send["appliedImages"]
        ))
        self.assertTrue(all(
            image["result"].get("studioApplied", {}).get("publishedAssetId") is None
            for image in designer_send["appliedImages"]
        ))

        vfx_res = self.call_tool("build_vfx_emitter", {
            "preset": "portal_swirl",
            "burstCount": 32,
            "buildInStudio": True,
        })
        self.assertTrue(vfx_res["ok"])
        self.assertTrue(vfx_res["builtInStudio"])

        mesh_spawn_res = self.call_tool("spawn_kit_mesh", {
            "query": "crystal",
            "scale": 1.25,
            "spawnInStudio": True,
        })
        self.assertTrue(mesh_spawn_res["ok"])
        self.assertTrue(mesh_spawn_res["meshPrioritized"])
        self.assertTrue(mesh_spawn_res["spawnedInStudio"])

        deslop_res = self.call_tool("de_slop_audit", {
            "texts": ["Furthermore — delve into this seamless realm!"],
            "includeStudio": True,
            "autoFix": False,
        })
        self.assertTrue(deslop_res["ok"])
        self.assertGreaterEqual(deslop_res["findingsCount"], 1)
        self.assertIn("meshTelemetry", deslop_res)

        chat_res = self.call_tool("operator_chat", {
            "action": "reply",
            "message": "Ready and prioritizing 3D meshes + Web UI import.",
        })
        self.assertTrue(chat_res["ok"])
        self.assertEqual(chat_res["channel"], "direct_operator_live_chat")

        kb_res = self.call_tool("kitbash_mesh_prop", {
            "preset": "runic_obelisk",
            "scale": 1.2,
            "interactive": True,
            "spawnInStudio": True,
        })
        self.assertTrue(kb_res["ok"])
        self.assertEqual(kb_res["meshPartsCount"], 3)
        self.assertEqual(kb_res["primitiveBlocksCount"], 0)
        self.assertTrue(kb_res["spawnedInStudio"])

        hb_res = self.call_tool("build_combat_hitbox", {
            "preset": "melee_combo",
            "baseDamage": 32,
            "maxReach": 14.0,
            "installInStudio": True,
        })
        self.assertTrue(hb_res["ok"])
        self.assertTrue(hb_res["installedInStudio"])

        cam_rig_res = self.call_tool("configure_camera_rig", {
            "preset": "over_shoulder_action",
            "fov": 74.0,
            "installInStudio": True,
        })
        self.assertTrue(cam_rig_res["ok"])
        self.assertTrue(cam_rig_res["installedInStudio"])

        sfx_bank_res = self.call_tool("generate_sfx_soundbank", {
            "pack": "combat_pack",
            "installInStudio": True,
        })
        self.assertTrue(sfx_bank_res["ok"])
        self.assertTrue(sfx_bank_res["installedInStudio"])

        exp_web_res = self.call_tool("export_ui_to_web", {
            "path": "StarterGui",
            "deSlop": True,
        })
        self.assertTrue(exp_web_res["ok"])
        self.assertIn("<div", exp_web_res["html"])

        cloud_started = time.monotonic()
        cloud_passed = False
        try:
            _, cloud_error, _ = self.mcp_http({"jsonrpc": "2.0", "id": "cloud-no-key", "method": "tools/call", "params": {"name": "open_cloud_action", "arguments": {"action": "datastore_list", "universeId": 1}}})
            self.assertTrue(cloud_error["result"]["isError"])
            self.assertIn("Missing Open Cloud API key", cloud_error["result"]["content"][0]["text"])
            cloud_passed = True
        finally:
            record_tool_metric("open_cloud_action", time.monotonic() - cloud_started, cloud_passed)
        if not nested_suite_reason():
            self_test = self.call_tool("self_test", {"includeStudioSmoke": False, "timeout": 600})
            self.assertTrue(self_test["ok"], msg=json.dumps(self_test.get("suite"), indent=2))
            self.assertEqual(len(self_test["toolMatrix"]), len(TOOL_SPECS))
            self.assertTrue(
                all(row["status"] == "pass" for row in self_test["toolMatrix"]),
                msg=json.dumps([row for row in self_test["toolMatrix"] if row["status"] != "pass"], indent=2),
            )
            self.assertTrue(self_test["coverageComplete"])
            print("SELF_TEST_VERIFICATION", self_test["humanTable"])

        biome = self.call_tool("build_biome", {"preset": "tundra", "center": [0, 0, 0], "size": [24, 24], "tileSize": 12, "seed": 7, "decorationDensity": 0})
        self.assertEqual(biome["tiles"], 4)
        self.assertEqual(biome["created"][0], "Workspace.ArenaBiome")
        sky = self.call_tool("build_skybox", {"faces": {k: f"rbxassetid://{1000+i}" for i, k in enumerate(("bk", "dn", "ft", "lf", "rt", "up"))}, "atmosphere": {"Density": 0.25, "Color": [0.5, 0.6, 0.8]}})
        self.assertTrue(sky["atmosphereCreated"])
        _, bad_sky, _ = self.mcp_http({"jsonrpc": "2.0", "id": "bad-sky-nested", "method": "tools/call", "params": {"name": "build_skybox", "arguments": {"faces": {"bk": "x", "dn": "x", "ft": "x", "lf": "x", "rt": "x", "up": "x", "silentlyIgnored": True}}}})
        self.assertTrue(bad_sky["result"]["isError"])
        self.assertIn("unknown", bad_sky["result"]["structuredContent"]["error"])
        self.call_tool("build_tree", {"parent": "Workspace", "tree": [{"name": "ScatterTemplate", "className": "Part", "properties": {"Anchored": True, "Position": [0, 2, 0]}}], "select": False})
        scattered = self.call_tool("scatter_props", {"sourcePath": "Workspace.ScatterTemplate", "center": [10, 2, 10], "radius": 12, "count": 4, "minSpacing": 0, "seed": 11})
        self.assertEqual(scattered["count"], 4)
        self.assertEqual(scattered["requestedCount"], 4)

        # 3D Scene & Physics Auditor catches unanchored parts and auto-fixes cleanly
        self.call_tool("build_tree", {
            "parent": "Workspace",
            "tree": [{
                "name": "LooseTestCrate",
                "className": "Part",
                "properties": {
                    "Anchored": False,
                    "Size": {"__t": "Vector3", "v": [4, 4, 4]},
                    "Position": {"__t": "Vector3", "v": [6, 5.5, 6]},
                },
            }],
        })
        scene_check = self.call_tool("audit_3d_scene", {"path": "Workspace"})
        self.assertIn("Workspace.LooseTestCrate", scene_check["unanchoredPaths"])
        scene_fixed = self.call_tool("audit_3d_scene", {"path": "Workspace", "autoFixUnanchored": True, "snapFloating": True})
        self.assertEqual(scene_fixed["errorCount"], 0)
        self.assertGreaterEqual(scene_fixed["autoFixedUnanchored"], 1)

        # P5-M1's three tools, called by name through the instrumented HTTP path: `self_test`
        # builds its coverage matrix from `call_tool("...")` literals plus recorded metrics,
        # so a tool exercised only by its own test class counts as untested.
        kit_audit = self.call_tool("audit_kit_integrity", {})
        self.assertTrue(kit_audit["ok"], json.dumps(kit_audit["errors"])[:400])
        self.assertEqual(kit_audit["checked"]["registryRows"], 4320)
        self.assertEqual(kit_audit["lockDriftTotal"], 0)

        ref_audit = self.call_tool("audit_asset_references", {"path": "Workspace"})
        self.assertEqual(ref_audit["errors"], [])
        self.assertTrue(ref_audit["scanned"]["liveTree"])
        self.assertTrue(ref_audit["scanned"]["liveScripts"])
        self.assertEqual(ref_audit["scanned"]["root"], "Workspace")

        suite = self.call_tool("run_testez_suite", {
            "testsDir": "roblox-kit/systems/mechanics/checkpoint-respawn/tests"})
        self.assertEqual(suite["installed"], 1)
        self.assertEqual(suite["specs"], ["CheckpointOrder"])
        self.assertTrue(suite["ok"], json.dumps(suite["session"])[:400])
        self.assertTrue(suite["containerRemoved"])
        self.assertEqual(suite["shimGapsTotal"], 0)
        # It writes into the place and then undoes it: nothing may be left behind.
        storage = self.call_tool("inspect_instance", {"path": "ServerStorage", "depth": 1})
        self.assertNotIn("ArenaTestSuites", json.dumps(storage.get("children", [])))

        # Full .rbxlx Place XML export + re-import round-trip
        with tempfile.TemporaryDirectory() as rbxlx_tmp:
            place_xml = Path(rbxlx_tmp) / "FullPlace.rbxlx"
            exp_place = self.call_tool("export_place_rbxlx", {"outputFile": str(place_xml), "offlineStarterPlace": True})
            self.assertTrue(place_xml.is_file())
            self.assertGreater(exp_place["bytes"], 5000)
            imp_place = self.call_tool("import_place_rbxlx", {"filePath": str(place_xml)})
            self.assertIn("Workspace", imp_place["servicesSynced"])

        _, skill_read, _ = self.mcp_http({
            "jsonrpc": "2.0",
            "id": "sk1",
            "method": "resources/read",
            "params": {"uri": "skill://roblox-stud-ui-design"},
        })
        self.assertIn("StudUI", skill_read["result"]["contents"][0]["text"])

        with urllib.request.urlopen(f"{self.base_url}/api/kit/image/kenney_ui/blue_btn_depth_gloss.png", timeout=5) as png_resp:
            png_bytes = png_resp.read()
            self.assertEqual(png_bytes[:8], b"\x89PNG\r\n\x1a\n")

        with urllib.request.urlopen(f"{self.base_url}/api/kit/audio/click_001.wav", timeout=5) as wav_resp:
            wav_bytes = wav_resp.read()
            self.assertEqual(wav_bytes[:4], b"RIFF")

        aud_res = self.call_tool("import_audio", {"repoAudio": "click_001.wav", "targetPath": "SoundService"})
        self.assertEqual(aud_res["studioCreated"], ["SoundService.click_001"])

        sys_res = self.call_tool("install_dropin_system", {"system": "liveops/codes"})
        self.assertIn("liveops/codes", sys_res["systemsInstalled"])
        self.assertGreaterEqual(sys_res["installedCount"], 3)

        ui_audit = self.call_tool("audit_ui_layout", {"prefab": "ui_kenney_shop_window"})
        self.assertIn("mobile", ui_audit["viewports"])
        self.assertGreaterEqual(ui_audit["viewports"]["desktop"]["elementCount"], 5)

        with tempfile.TemporaryDirectory() as rbx_tmp:
            out_rbx = Path(rbx_tmp) / "exported_shop.rbxmx"
            exp_res = self.call_tool("export_rbxmx", {"prefab": "ui_kenney_shop_window", "outputFile": str(out_rbx)})
            self.assertTrue(out_rbx.is_file())
            self.assertGreater(exp_res["bytes"], 500)
            imp_rbx = self.call_tool("import_rbxmx", {"filePath": str(out_rbx), "parent": "StarterGui"})
            self.assertEqual(len(imp_rbx["created"]), 1)

        import base64 as _b64
        from image_pipeline import encode_png_rgba, generate_procedural_rgba
        w, h, rgba = generate_procedural_rgba("icon_gem", 32, 32)
        b64_uri = "data:image/png;base64," + _b64.b64encode(encode_png_rgba(w, h, rgba)).decode("ascii")

        imp_res = self.call_tool("import_image", {
            "base64Data": b64_uri,
            "name": "test_badge_gem",
            "saveToRepo": False,
            "useEditableImage": True,
            "targetPath": "Workspace.Baseplate",
            "applyMode": "billboard",
        })
        self.assertEqual(imp_res["width"], 32)
        self.assertTrue(imp_res["studioApplied"]["editableCreated"])
        self.assertEqual(imp_res["studioApplied"]["appliedTo"], "Workspace.Baseplate.test_badge_gem.Icon")

        mod_res = self.call_tool("install_kit_module", {"module": "all", "parent": "ReplicatedStorage.Shared"})
        self.assertGreaterEqual(mod_res["count"], 12)

        prefab_res = self.call_tool("spawn_prefab", {"prefab": "ui_kenney_shop_window"})
        self.assertEqual(prefab_res["created"], ["StarterGui.KenneyShopGui"])

        tmpl_res = self.call_tool("install_template", {"template": "full_stud_ui_suite"})
        self.assertEqual(len(tmpl_res["installedModules"]), 5)
        self.assertEqual(len(tmpl_res["installedScripts"]), 2)

    def test_02a_plugin_handoff_uses_shared_studio_surfaces(self):
        from mcp_core import is_tool_call_read_only

        capabilities = self.call_tool("manage_plugin_handoff", {"action": "capabilities"})
        self.assertEqual(capabilities["protocol"], "arena-studio-plugin-handoff/1")
        self.assertTrue(capabilities["sharedSurfaces"]["studioSelection"]["available"])
        self.assertTrue(capabilities["sharedSurfaces"]["collectionServiceTags"]["available"])
        self.assertTrue(capabilities["sharedSurfaces"]["instanceAttributes"]["available"])
        self.assertFalse(capabilities["externalPluginDiscovery"]["available"])
        self.assertFalse(capabilities["externalPluginActivation"]["available"])
        self.assertTrue(capabilities["persistence"]["writesPlaceData"])

        self.assertTrue(is_tool_call_read_only("manage_plugin_handoff", {"action": "capabilities"}))
        self.assertTrue(is_tool_call_read_only("manage_plugin_handoff", {"action": "inspect"}))
        self.assertFalse(is_tool_call_read_only("manage_plugin_handoff", {"action": "publish"}))
        self.assertFalse(is_tool_call_read_only("manage_plugin_handoff", {"action": "clear"}))
        with self.assertRaisesRegex(ValueError, "requires handoffId"):
            execute_tool(None, "manage_plugin_handoff", {"action": "clear"})
        with self.assertRaisesRegex(ValueError, "16 KiB"):
            execute_tool(None, "manage_plugin_handoff", {
                "action": "publish", "paths": ["Workspace.Door"],
                "metadata": {"oversized": "x" * (16 * 1024)},
            })

        handoff_id = "interop-test-handoff-1"
        published = self.call_tool("manage_plugin_handoff", {
            "action": "publish",
            "paths": ["Workspace.Door", "Workspace.Baseplate"],
            "handoffId": handoff_id,
            "label": "lighting plugin input",
            "metadata": {"source": "ArenaBridge", "intent": "review selected geometry"},
        })
        self.assertEqual(published["count"], 2)
        self.assertEqual(published["selectedCount"], 2)
        self.assertEqual(published["handoffId"], handoff_id)
        self.assertTrue(published["placeDataPersisted"])
        self.assertGreater(published["metadataJsonBytes"], 0)
        self.assertEqual(self.call_tool("manage_selection", {"action": "get"})["count"], 2)

        inspected = self.call_tool("manage_plugin_handoff", {
            "action": "inspect", "handoffId": handoff_id,
        })
        self.assertEqual(inspected["total"], 2)
        self.assertEqual({row["path"] for row in inspected["handoffs"]}, {
            "Workspace.Door", "Workspace.Baseplate",
        })
        self.assertTrue(all(row["label"] == "lighting plugin input" for row in inspected["handoffs"]))
        self.assertTrue(all("review selected geometry" in row["metadataJson"] for row in inspected["handoffs"]))

        cleared = self.call_tool("manage_plugin_handoff", {"action": "clear", "handoffId": handoff_id})
        self.assertEqual(cleared["count"], 2)
        self.assertEqual(self.call_tool("manage_plugin_handoff", {
            "action": "inspect", "handoffId": handoff_id,
        })["total"], 0)
        door_attributes = self.call_tool("manage_attributes", {"action": "get", "paths": ["Workspace.Door"]})
        self.assertNotIn("ArenaBridge_HandoffId", door_attributes["results"][0]["attributes"])
        self.assertTrue(door_attributes["results"][0]["attributes"]["Locked"])
        door_tags = self.call_tool("manage_tags", {"action": "get", "paths": ["Workspace.Door"]})
        self.assertIn("Interactable", door_tags["results"][0]["tags"])
        self.assertNotIn(capabilities["tag"], door_tags["results"][0]["tags"])

        selection_handoff = self.call_tool("manage_plugin_handoff", {"action": "publish"})
        self.assertEqual(selection_handoff["count"], 2)
        self.assertTrue(selection_handoff["handoffId"])
        cleared_by_path = self.call_tool("manage_plugin_handoff", {
            "action": "clear", "paths": ["Workspace.Baseplate"],
        })
        self.assertEqual(cleared_by_path["count"], 1)
        self.assertEqual(self.call_tool("manage_plugin_handoff", {
            "action": "inspect", "handoffId": selection_handoff["handoffId"],
        })["total"], 1)
        self.call_tool("manage_plugin_handoff", {
            "action": "clear", "handoffId": selection_handoff["handoffId"],
        })

    def test_02b_workflow_canvas_tools_end_to_end(self):
        """The canvas tools are bridge-only, so they run here without a Studio peer:
        read the board, read the scorecard, push one task, then render the brief."""
        board = self.call_tool("workflow_board", {"action": "board"})
        self.assertEqual(board["schema"], "arena-workflow/1")
        self.assertIn("lanes", board)
        self.assertEqual(board["version"], "8.5.0")

        pushed = self.call_tool("workflow_board", {
            "action": "push_task", "title": "E2E canvas task", "priority": "high",
            "actor": "e2e-suite",
        })
        self.assertEqual(pushed["action"], "push_task")
        self.assertIn("task-" + pushed["task"]["id"], [n["id"] for n in
                                                       self.call_tool("workflow_board", {"action": "board"})["nodes"]])
        agent = self.call_tool("agent_bus", {
            "action": "register", "name": "Facility MCP E2E Agent", "role": "containment",
        })
        adopted = self.call_tool("workflow_board", {
            "action": "facility_adopt", "taskId": pushed["task"]["id"],
            "risk": "HE", "workType": "insight", "form": "porcelain-choir", "day": 2,
        })
        self.assertIn("facility-abnormality", adopted["task"]["tags"])
        breached = self.call_tool("workflow_board", {
            "action": "facility_breach", "taskId": pushed["task"]["id"],
            "reason": "MCP end-to-end containment alarm",
        })
        self.assertEqual(breached["task"]["status"], "blocked")
        order = self.call_tool("workflow_board", {
            "action": "facility_suppression_order", "taskId": pushed["task"]["id"],
            "agentId": agent["id"], "reason": "Stabilize and document verified containment.", "day": 2,
        })
        self.assertIn("facility-suppression", order["task"]["tags"])
        self.assertIn("facility-source:" + pushed["task"]["id"], order["task"]["tags"])

        scores = self.call_tool("workflow_board", {"action": "scorecard"})
        self.assertIn("agents", scores)
        brief = self.call_tool("workflow_brief", {"format": "markdown", "title": "E2E brief"})
        self.assertIn("# E2E brief", brief["markdown"])
        self.assertIn("E2E canvas task", brief["markdown"])

    def test_03_mcp_stdio_ndjson_and_lsp_framing_plus_readonly_mode(self):
        env = dict(os.environ)
        env["BRIDGE_URL"] = self.base_url
        env["BRIDGE_TOKEN"] = self.token

        # Spawn real mcp_server.py process in --read-only Inspector mode attached to live server
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "mcp_server.py"), "--port", str(self.port), "--read-only"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            # 1) Send newline-delimited JSON-RPC initialize + ping_studio read tool + blocked write_script
            reqs = [
                {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "ping_studio", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "diagnose_connection", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "audit_onboarding_plan", "arguments": {"milestones": [{"id": "first", "objective": "Try", "completionEvidence": "server", "recovery": "retry"}]}}},
                {"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {"name": "skill_references", "arguments": {"name": "roblox-world-streaming", "action": "read", "path": "references/streaming-test-matrix.md"}}},
                {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "search_tools", "arguments": {"query": "write_script"}}},
                {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "audit_localization", "arguments": {"entries": [{"key": "hello", "source": "{1:num}", "translations": {"fr": "{1:int}"}}], "locales": ["fr"]}}},
                {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "failed datastore load", "includeReferences": True}}},
                {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "skill_references", "arguments": {"name": "roblox-lessons", "action": "read", "path": "references/ui.md"}}},
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {
                    "name": "manage_attributes",
                    "arguments": {"action": "set", "paths": ["Workspace.Door"], "attributes": {"Hack": 1}},
                }},
            ]
            for r in reqs:
                proc.stdin.write((json.dumps(r) + "\n").encode("utf-8"))
            proc.stdin.flush()

            responses = {}
            for _ in range(10):
                line = proc.stdout.readline().decode("utf-8").strip()
                msg = json.loads(line)
                responses[msg["id"]] = msg

            self.assertIn("Read-Only Inspector", responses[10]["result"]["instructions"])
            self.assertFalse(responses[11]["result"]["isError"])
            self.assertFalse(responses[13]["result"]["isError"])
            self.assertFalse(responses[14]["result"]["isError"])
            self.assertFalse(responses[15]["result"]["isError"])
            self.assertFalse(responses[16]["result"]["isError"])
            self.assertFalse(responses[17]["result"]["isError"])
            self.assertTrue(responses[18]["result"]["structuredContent"]["ok"])
            self.assertIn("Two clients", responses[19]["result"]["structuredContent"]["content"])
            self.assertTrue(responses[17]["result"]["structuredContent"]["bridge"]["inspectorMode"])
            self.assertNotIn("write_script", [x["name"] for x in responses[16]["result"]["structuredContent"]["results"]])
            self.assertEqual(responses[15]["result"]["structuredContent"]["issues"][0]["code"], "format_mismatch")
            self.assertIn("roblox-data-reliability", [item["name"] for item in responses[14]["result"]["structuredContent"]["results"]])
            self.assertTrue(responses[14]["result"]["structuredContent"]["referenceSearch"]["complete"])
            self.assertIn("TextScaled", responses[13]["result"]["structuredContent"]["content"])
            self.assertTrue(responses[12]["result"]["isError"])
            self.assertIn("Blocked by Read-Only Inspector", responses[12]["result"]["content"][0]["text"])

            # 2) Also verify LSP Content-Length header framing works cleanly on the exact same server!
            lsp_payload = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
            proc.stdin.write(f"Content-Length: {len(lsp_payload)}\r\n\r\n".encode("ascii") + lsp_payload)
            proc.stdin.flush()

            hdr_line = proc.stdout.readline().decode("ascii").strip()
            self.assertTrue(hdr_line.lower().startswith("content-length:"))
            body_len = int(hdr_line.split(":")[1].strip())
            blank = proc.stdout.readline()
            self.assertEqual(blank.strip(), b"")
            lsp_body = json.loads(proc.stdout.read(body_len).decode("utf-8"))
            self.assertEqual(lsp_body["id"], 99)
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.terminate()
            proc.wait(timeout=5)

    def test_05_mcp_stdio_standalone_embedded_bridge(self):
        fresh_port = _free_port()
        env = dict(os.environ)
        env.pop("BRIDGE_URL", None)
        env["BRIDGE_TOKEN"] = "embedded-tok-123"

        proc = subprocess.Popen(
            [sys.executable, str(HERE / "mcp_server.py"), "--port", str(fresh_port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            proc.stdin.write((json.dumps({
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {"name": "get_studio_state", "arguments": {}},
            }) + "\n").encode("utf-8"))
            proc.stdin.flush()

            line = proc.stdout.readline().decode("utf-8").strip()
            msg = json.loads(line)
            self.assertEqual(msg["id"], 201)
            self.assertFalse(msg["result"]["isError"])
            self.assertEqual(msg["result"]["structuredContent"]["bridge"]["mcp_tools"], len(TOOL_SPECS))
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.terminate()
            proc.wait(timeout=5)

    def test_04_cli_utf8_round_trip(self):
        env = dict(os.environ, BRIDGE_URL=self.base_url, BRIDGE_TOKEN=self.token)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".lua", encoding="utf-8", delete=False) as tf:
            # Contains non-ASCII em-dash (—) and middle-dot (·) that previously broke on Windows cp1252!
            tf.write("-- Pale Watcher — phase · 1\nreturn { title = 'Watcher — Phase · 1' }\n")
            tf_path = tf.name
        try:
            proc = subprocess.run(
                [sys.executable, str(HERE / "arena_studio.py"), "script", "ServerScriptService", "Utf8Probe", tf_path, "--class", "ModuleScript"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            read_back = self.call_tool("script_read", {"path": "ServerScriptService.Utf8Probe"})
            self.assertIn("Watcher — Phase · 1", read_back["source"])
        finally:
            os.unlink(tf_path)




class TestV54ConfirmationGate(unittest.TestCase):
    """v5.4.0: MRTR confirmations, subscription streams and call provenance."""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "gate-secret-v54"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-v54-state-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=cls.port, token=cls.token, state_dir=cls.state_dir,
            require_confirm="write", confirm_ttl_seconds=120, confirm_wait_seconds=6,
        )
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(target=run_mock_loop,
                                           args=(cls.base_url, cls.token, cls.stop_mock), daemon=True)
        cls.mock_thread.start()
        for _ in range(60):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)
        cls.dispatcher = cls.state.mcp_dispatcher
        # v6.1.0 (P0-S1): a client's own `inputResponses` no longer satisfies the
        # gate unless the operator opts in — the elicitation capability arrives in
        # per-request `_meta` that the caller writes, so accepting it by default
        # let an agent approve its own destructive call. This class tests the
        # in-band MRTR mechanism itself, so it opts in. The default (refuse) and
        # the reason the caller sees are pinned by
        # TestV61SecurityHardening.test_a_client_cannot_answer_its_own_confirmation.
        cls.state.confirm_gate.trust_client_answers = True
        cls.modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        cls.caps = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {
                        "extensions": {"io.modelcontextprotocol/tasks": {}}, "elicitation": {}}}

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.state._reaper_stop.set()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        # Confirmations and "remember this" allowances live on the shared
        # dispatcher, so each test starts from a clean registry.
        gate = self.dispatcher.gate
        with gate._lock:
            gate._pending.clear()
            gate._allowances.clear()
            gate._decisions.clear()
            gate._consumed.clear()
        with self.dispatcher._sub_lock:
            self.dispatcher.subscriptions.clear()

    # -- helpers ---------------------------------------------------------

    def call(self, msg_id, method, params=None, meta=None):
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method, "_meta": dict(meta or self.modern)}
        if params is not None:
            msg["params"] = params
        return self.dispatcher.handle_payload(msg)

    def gated_call(self, args=None, extra_params=None, meta=None, principal=None):
        params = {"name": "delete_instance", "arguments": args or {"paths": ["Workspace.Baseplate"]}}
        if extra_params:
            params.update(extra_params)
        if principal:
            meta = dict(meta or self.modern)
            meta["x-arena-principal"] = principal
        return self.call("gated", "tools/call", params, meta=meta)

    def rest(self, path, method="GET", body=None):
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw

    def answer(self, request_id, action="approve", **extra):
        body = {"action": action, "requestId": request_id}
        body.update(extra)
        return self.rest("/api/confirmations", "POST", body)

    # -- policy ----------------------------------------------------------

    def test_gate_is_off_unless_the_operator_turns_it_on(self):
        from mcp_core import MCPDispatcher
        default = MCPDispatcher(self.state.mcp_client)
        self.assertFalse(default.gate.enabled)
        listed = default.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        flagged = [t["name"] for t in listed["result"]["tools"]
                   if (t.get("execution") or {}).get("confirmationRequired")]
        self.assertEqual(flagged, [])
        mine = self.dispatcher.handle_payload({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        gated = {t["name"] for t in mine["result"]["tools"]
                 if (t.get("execution") or {}).get("confirmationRequired")}
        self.assertIn("delete_instance", gated)
        self.assertNotIn("get_studio_state", gated)

    def test_reads_stay_free_in_write_mode_even_on_write_capable_tools(self):
        """Mode `write` gates writes, not tools that happen to be able to write.
        `manage_device_simulator`/`bridge_ops` are reads when their action is a
        read; gating those would leave a locked-down bridge blind to its own state
        (and unable to answer the very queue it is waiting on)."""
        free = (
            ("manage_device_simulator", {"action": "status"}),
            ("bridge_ops", {"action": "status"}),
            ("playtest_capabilities", {}),
            ("get_studio_state", {}),
        )
        for index, (name, arguments) in enumerate(free, start=1):
            res = self.call(f"free-{index}", "tools/call", {"name": name, "arguments": arguments})
            self.assertNotIn("error", res, name)
            self.assertNotEqual(res["result"].get("resultType"), "input_required", name)
        # The same tool, asked to mutate, is gated.
        mutate = self.call("mut", "tools/call", {
            "name": "manage_device_simulator",
            "arguments": {"action": "set_device", "deviceId": "iPhone15Pro"},
        })
        self.assertEqual(mutate["result"]["resultType"], "input_required")
        self.assertEqual(mutate["result"]["structuredContent"]["tool"], "manage_device_simulator")
        self.assertEqual(self.dispatcher.gate.status()["pendingCount"], 1)

    def test_mixed_mutations_require_confirmation(self):
        for i, (name, arguments) in enumerate((
                ("agent_bus", {"action": "post", "body": "hello"}),
                ("agent_bus", {"action": "export", "path": "output.md"}),
                ("self_test", {}), ("require_fresh", {"path": "game.X"}),
                ("render_offline", {"tree": {}, "saveFile": "output.png"}),
                ("audit_ui_layout", {"deviceSweep": True}))):
            result = self.call(f"mixed-{i}", "tools/call", {"name": name, "arguments": arguments})["result"]
            self.assertEqual(result.get("resultType"), "input_required", name)
        read = self.call("bus-read", "tools/call", {"name": "agent_bus", "arguments": {"action": "stats"}})["result"]
        self.assertNotEqual(read.get("resultType"), "input_required")

    def test_gate_status_reports_the_policy_in_force(self):
        from confirm_gate import ConfirmGate, GATE_VERSION
        status = self.dispatcher.gate.status()
        self.assertEqual(status["mode"], "write")
        self.assertEqual(status["gateScope"], "every tool that is not annotated readOnlyHint")
        self.assertEqual(status["gatedTools"], [], "only `destructive` names a fixed list")
        self.assertGreater(status["destructiveToolCount"], 0)
        self.assertEqual(status["version"], GATE_VERSION)
        off = ConfirmGate(mode="off")
        self.assertEqual(off.status()["gateScope"], "nothing")
        self.assertFalse(off.enabled)

    def test_write_mode_leaves_reads_free_and_all_mode_gates_everything(self):
        from confirm_gate import ConfirmGate
        from mcp_core import MCPDispatcher
        strict = MCPDispatcher(self.state.mcp_client, gate=ConfirmGate(mode="all"))
        strict_result = strict.handle_payload({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "_meta": dict(self.modern),
            "params": {"name": "get_studio_state", "arguments": {}}})["result"]
        self.assertEqual(strict_result["resultType"], "input_required",
                         "`all` is the lockdown mode: even a read needs a person")
        for name in ("get_studio_state", "ping_studio", "playtest_capabilities"):
            res = self.call(name, "tools/call", {"name": name, "arguments": {}})["result"]
            self.assertNotEqual(res.get("resultType"), "input_required", msg=name)
            self.assertFalse(res.get("isError"), msg=name)
        self.assertEqual(self.dispatcher.gate.status()["pending"], [])

    def test_modern_gated_call_answers_input_required_with_a_signed_state(self):
        res = self.gated_call()["result"]
        self.assertEqual(res["resultType"], "input_required")
        self.assertEqual(list(res["inputRequests"]), ["confirm"])
        elicit = res["inputRequests"]["confirm"]["params"]
        self.assertEqual(elicit["mode"], "form")
        self.assertEqual(elicit["requestedSchema"]["required"], ["decision"])
        self.assertIn("Workspace.Baseplate", elicit["message"])
        self.assertEqual(res["structuredContent"]["reason"], "confirmation_required")
        self.assertIn("requestId", res["structuredContent"])
        self.assertIn("io.modelcontextprotocol/serverInfo", res["_meta"])
        state = self.dispatcher.gate.parse_state(res["requestState"])
        self.assertEqual(state["aud"], "tools/call")
        self.assertAlmostEqual(state["exp"], state["iat"] + 120, places=0)
        # Tamper with the tag's FIRST character, not its last two. `requestState` is
        # `<body>.<tag>` with an unpadded base64url tag over a 16-byte HMAC, so the final
        # two characters jointly encode one byte: rewriting them as "aa" reproduced the
        # original digest for roughly 1 tag in 273 (any tag ending "aQ"), which made this
        # assertion pass for nothing on those runs. The first character owns the top six
        # bits of byte 0, so flipping it always yields a different digest — and the
        # assertNotEqual keeps the test honest if the encoding ever changes underneath it.
        body, tag = res["requestState"].rsplit(".", 1)
        tampered = body + "." + ("A" if tag[0] != "A" else "B") + tag[1:]
        self.assertNotEqual(tampered, res["requestState"])
        with self.assertRaises(Exception) as ctx:
            self.dispatcher.gate.parse_state(tampered)
        self.assertEqual(ctx.exception.reason, "bad_signature")

    def test_an_approval_belongs_to_the_principal_it_was_issued_to(self):
        res = self.gated_call()["result"]
        state = res["requestState"]
        self.answer(res["structuredContent"]["requestId"])
        # The approval is recorded for `owner`; another caller cannot spend it.
        other = self.gated_call(principal="other-agent", extra_params={
            "requestState": state,
            "inputResponses": {"confirm": {"action": "accept", "content": {"decision": "approve"}}},
        })
        self.assertEqual(other["result"]["resultType"], "input_required")
        self.assertEqual(other["result"]["structuredContent"]["reason"], "principal_mismatch")
        # It survives for its owner, exactly once.
        mine = self.gated_call(extra_params={"requestState": state,
                                            "inputResponses": {"confirm": {"action": "accept"}}})
        self.assertNotEqual(mine["result"].get("resultType"), "input_required")
        third = self.gated_call(extra_params={"requestState": state,
                                             "inputResponses": {"confirm": {"action": "accept"}}})
        self.assertEqual(third["result"]["structuredContent"]["reason"], "replayed")

    def test_request_state_is_bound_to_arguments_and_single_use(self):
        first = self.gated_call()["result"]
        state = first["requestState"]
        swapped = self.gated_call(args={"paths": ["Workspace.Treasure"]}, extra_params={
            "requestState": state,
            "inputResponses": {"confirm": {"action": "accept", "content": {"decision": "approve"}}},
        })
        self.assertEqual(swapped["result"]["structuredContent"]["reason"], "digest_mismatch")
        self.answer(first["structuredContent"]["requestId"])
        ran = self.gated_call(extra_params={"requestState": state,
                                            "inputResponses": {"confirm": {"action": "accept"}}})
        self.assertNotEqual(ran["result"].get("resultType"), "input_required")
        replay = self.gated_call(extra_params={"requestState": state,
                                               "inputResponses": {"confirm": {"action": "accept"}}})
        self.assertEqual(replay["result"]["resultType"], "input_required")
        self.assertEqual(replay["result"]["structuredContent"]["reason"], "replayed")
        # The re-prompt is a *new* request: the fresh token is not approved yet.
        fresh = replay["result"]["structuredContent"]["requestId"]
        self.assertNotEqual(fresh, first["structuredContent"]["requestId"])

    def test_a_client_that_cannot_ask_a_human_never_self_approves(self):
        res = self.gated_call()["result"]
        blind_caps = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                      "io.modelcontextprotocol/clientCapabilities": {}}
        retry = self.gated_call(meta=blind_caps, extra_params={
            "requestState": res["requestState"],
            "inputResponses": {"confirm": {"action": "accept"}},
        })
        self.assertEqual(retry["result"]["resultType"], "input_required")
        self.assertIn("arena_studio.py approve", retry["result"]["structuredContent"]["note"])
        self.answer(res["structuredContent"]["requestId"], "deny")

    def test_operator_approval_through_the_cli_unblocks_a_legacy_call(self):
        # Legacy clients have no MRTR, so the bridge waits and a human answers
        # out-of-band — here through arena_studio.py itself, end to end.
        outcome = {}

        def run_legacy():
            meta = {"io.modelcontextprotocol/protocolVersion": "2025-11-25"}
            outcome["res"] = self.call("legacy", "tools/call", {
                "name": "write_script",
                "arguments": {"parent": "ServerStorage", "name": "GatedByOperator",
                              "className": "ModuleScript", "source": "return 'written under approval'"},
            }, meta=meta)

        thread = threading.Thread(target=run_legacy)
        thread.start()
        request_id = None
        for _ in range(200):
            pending = self.dispatcher.gate.status()["pending"]
            if pending:
                request_id = pending[0]["requestId"]
                break
            time.sleep(0.02)
        self.assertIsNotNone(request_id, "the call should be parked on a confirmation")
        proc = subprocess.run(
            [sys.executable, str(HERE / "arena_studio.py"), "approve", request_id, "--note", "pair-tested"],
            capture_output=True, text=True, timeout=90, cwd=str(HERE),
            env={**os.environ, "BRIDGE_URL": self.base_url, "BRIDGE_TOKEN": self.token},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("approved", proc.stdout)
        thread.join(40)
        self.assertNotIn("error", outcome["res"], msg=json.dumps(outcome["res"]))
        written = outcome["res"]["result"]["structuredContent"]
        self.assertTrue(written["ok"], msg=json.dumps(written))
        read_back = self.call("read", "tools/call", {"name": "script_read", "arguments": {
            "path": "ServerStorage.GatedByOperator"}})
        self.assertIn("written under approval", read_back["result"]["structuredContent"]["source"])
        self.call("cleanup", "tools/call", {"name": "delete_instance",
                                            "arguments": {"paths": ["ServerStorage.GatedByOperator"]}})
        for row in self.dispatcher.gate.status()["pending"]:
            self.answer(row["requestId"])
        self.assertEqual(self.dispatcher.gate.status()["pending"], [])

    def test_legacy_wait_timeout_names_the_request_id(self):
        from confirm_gate import ConfirmGate
        from mcp_core import MCPDispatcher
        short = MCPDispatcher(self.state.mcp_client, gate=ConfirmGate(mode="all", ttl_seconds=30),
                              legacy_wait_seconds=0.4)
        err = short.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "delete_instance",
                                               "arguments": {"paths": ["Workspace.Baseplate"]}}})
        self.assertTrue(err["result"]["isError"])
        detail = err["result"]["structuredContent"]
        self.assertEqual(detail["reason"], "confirmation_timeout")
        self.assertIn("requestId", detail)
        # a dispatcher built outside the server has its own queue, so check it
        # directly rather than through /api/confirmations.
        pending = short.gate.status()["pending"]
        self.assertEqual([r["requestId"] for r in pending], [detail["requestId"]])
        denied = short.gate.resolve(detail["requestId"], {"approve": False, "note": "no"},
                                    source="operator")
        self.assertEqual(denied["state"], "denied")

    def test_deny_is_final_counted_and_audited(self):
        res = self.gated_call()["result"]
        request_id = res["structuredContent"]["requestId"]
        denied = self.answer(request_id, "deny", note="not in this place")
        self.assertEqual(denied["state"], "denied")
        retry = self.gated_call(extra_params={"requestState": res["requestState"],
                                             "inputResponses": {"confirm": {"action": "decline"}}})
        self.assertEqual(retry["result"]["structuredContent"]["reason"], "declined")
        counters = self.dispatcher.gate.status()["counters"]
        self.assertGreaterEqual(counters["denied"], 1)
        audit = self.rest("/api/audit?limit=60")
        self.assertIn("mcp.confirm.denied", [e["action"] for e in audit["entries"]])
        events = self.rest("/api/events?once=1&since=0&limit=200")
        kinds = [e["kind"] for e in (events.get("events") or [])]
        self.assertIn("mcp.confirm.denied", kinds)

    def test_gated_task_flips_to_input_required_and_tasks_update_answers_it(self):
        handle = self.gated_call(extra_params={"task": {"ttl": 60000}}, meta=self.caps)["result"]
        self.assertEqual(handle["resultType"], "task")
        self.assertEqual(handle["status"], "working")
        task_id = handle["taskId"]
        view = {}
        for _ in range(200):
            view = self.call("get", "tasks/get", {"taskId": task_id}, meta=self.caps)["result"]
            if view["status"] != "working":
                break
            time.sleep(0.05)
        self.assertEqual(view["status"], "input_required", msg=json.dumps(view))
        self.assertEqual(list(view["inputRequests"]), ["confirm"])
        blind = self.call("blind-update", "tasks/update",
                          {"taskId": task_id, "inputResponses": {"confirm": {"action": "accept"}}},
                          meta={"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                "io.modelcontextprotocol/clientCapabilities": {}})
        self.assertEqual(blind["error"]["code"], -32021)
        self.assertEqual(blind["error"]["data"]["requiredCapability"], "elicitation")
        answered = self.call("update", "tasks/update", {"taskId": task_id, "inputResponses": {
            "confirm": {"action": "accept", "content": {"decision": "approve", "remember": True}}}}, meta=self.caps)
        self.assertEqual(answered["result"]["decision"], "approved")
        for _ in range(200):
            view = self.call("get2", "tasks/get", {"taskId": task_id}, meta=self.caps)["result"]
            if view["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        self.assertIn(view["status"], ("completed", "failed"), msg=json.dumps(view))
        self.assertTrue(self.dispatcher.gate.allowance_active("delete_instance", "owner"),
                        "remember=True must open a documented allowance window")
        # Inside the allowance the same tool runs without asking again.
        quiet = self.gated_call(args={"paths": ["ServerStorage.Nonexistent"]})
        self.assertNotEqual(quiet["result"].get("resultType"), "input_required")

    def test_cancel_and_expiry_leave_the_gate_consistent(self):
        res = self.gated_call()["result"]
        request_id = res["structuredContent"]["requestId"]
        self.assertTrue(self.dispatcher.gate.cancel(request_id, reason="test cancel"))
        self.assertFalse(self.dispatcher.gate.cancel(request_id, reason="again"))
        retry = self.gated_call(extra_params={"requestState": res["requestState"],
                                             "inputResponses": {"confirm": {"action": "accept"}}})
        # A cancelled request's token is spent, so the caller is re-prompted.
        self.assertEqual(retry["result"]["resultType"], "input_required")
        self.assertEqual(retry["result"]["structuredContent"]["reason"], "replayed")
        pending = self.dispatcher.gate.status()["pending"]
        self.assertEqual([r["requestId"] for r in pending],
                         [retry["result"]["structuredContent"]["requestId"]])
        again = self.gated_call(extra_params={"requestState": retry["result"]["requestState"]})["result"]
        self.assertEqual(again["resultType"], "input_required")
        # Nothing is stale yet, so a sweep is a no-op...
        self.assertEqual(self.rest("/api/confirmations", "POST", {"action": "expire"})["swept"], 0)
        # ...and the reaper's sweep fires once the window closes (clock forced).
        rec = self.dispatcher.gate.pending(again["structuredContent"]["requestId"])
        rec.expires = time.time() - 1
        self.assertEqual(self.rest("/api/confirmations", "POST", {"action": "expire"})["swept"], 1)
        self.assertGreaterEqual(self.dispatcher.gate.status()["counters"]["expired"], 1)
        self.assertEqual(self.dispatcher.gate.status()["pending"], [])

    def test_ops_health_and_metrics_expose_the_gate(self):
        health = self.rest("/api/health")
        self.assertEqual(health["confirmGate"]["mode"], "write")
        self.assertIn("counters", health["confirmGate"])
        self.assertNotIn("pending", health["confirmGate"],
                         "the open health endpoint must not leak argument previews")
        ops = self.rest("/api/ops")
        gate_ops = ops["mcp"]["confirmGate"]
        self.assertEqual(gate_ops["mode"], "write")
        self.assertTrue(gate_ops["enabled"])
        self.assertIn("pending", gate_ops)
        self.assertIn("allowances", gate_ops)
        self.assertIn("subscriptions", ops["mcp"])
        text = self.rest("/api/metrics?format=prometheus")
        self.assertIsInstance(text, str)
        self.assertIn("bridge_confirmations_pending", text)
        self.assertIn("bridge_mcp_subscriptions", text)

    def test_bridge_ops_reads_the_queue_but_cannot_unblock_itself(self):
        res = self.gated_call()["result"]
        request_id = res["structuredContent"]["requestId"]
        listed = self.call("ops-list", "tools/call", {"name": "bridge_ops", "arguments": {"action": "confirmations"}})
        pending = listed["result"]["structuredContent"].get("pending") or []
        self.assertIn(request_id, [row["requestId"] for row in pending])
        self.assertTrue(listed["result"]["structuredContent"]["ok"])
        self_answer = self.call("ops-approve", "tools/call", {"name": "bridge_ops", "arguments": {
            "action": "confirm_approve", "requestId": request_id, "note": "let me in"}})
        refusal = self_answer["result"]["structuredContent"]
        self.assertFalse(refusal["ok"])
        self.assertEqual(refusal["reason"], "operator_only")
        self.assertTrue(any("arena_studio.py approve" in hint for hint in refusal["howToAnswer"]))
        # Still pending: the refusal changed nothing.
        self.assertIn(request_id, [row["requestId"] for row in
                                  self.dispatcher.gate.status()["pending"]])
        # A different principal on the same bridge may answer it.
        other = self.call("ops-approve-other", "tools/call", {"name": "bridge_ops", "arguments": {
            "action": "confirm_approve", "requestId": request_id, "note": "reviewed"}})
        # the caller principal comes from the connection, so this client is still
        # `owner`; the operator path (REST, admin scope) is the one that works.
        self.assertEqual(other["result"]["structuredContent"]["reason"], "operator_only")
        self.answer(request_id)
        ran = self.gated_call(extra_params={"requestState": res["requestState"],
                                           "inputResponses": {"confirm": {"action": "accept"}}})
        self.assertNotEqual(ran["result"].get("resultType"), "input_required")
        subs = self.call("ops-subs", "tools/call", {"name": "bridge_ops", "arguments": {"action": "subscriptions"}})
        self.assertIn("subscriptions", subs["result"]["structuredContent"])

    def test_subscriptions_listen_pumps_resource_updates(self):
        from mcp_core import take_subscription_stream
        self.state.publish_mcp_event("console.output", {"message": "before the subscription"})
        ack = self.call("sub", "subscriptions/listen", {"types": ["resourceSubscriptions", "toolsListChanged"],
                                                        "maxSeconds": 0.35, "pollSeconds": 0.05})
        self.assertNotIn("error", ack)
        marker = take_subscription_stream(ack)
        self.assertTrue(marker and marker.get("subscriptionId"))
        self.assertNotIn("_arenaStream", ack["result"])
        live = self.rest("/api/subscriptions")
        self.assertGreaterEqual(live["count"], 1)
        self.assertEqual(live["subscriptions"][0]["types"], ["toolsListChanged", "resourceSubscriptions"])
        self.assertIn("studio://state", live["subscriptions"][0]["resources"])

        frames = []
        report = self.dispatcher.pump_subscription(marker["subscriptionId"], frames.append,
                                                   max_seconds=0.5, poll_seconds=0.05)
        self.assertTrue(report["ok"])
        self.assertGreaterEqual(report["emitted"], 1)
        tagged = {f["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] for f in frames}
        self.assertEqual(tagged, {marker["subscriptionId"]})
        # a finished `maxSeconds` pump retires the subscription on its own
        after = self.rest("/api/subscriptions")
        self.assertEqual(after["count"], 0)
        closed = self.rest("/api/subscriptions/close", "POST", {"subscriptionId": marker["subscriptionId"]})
        self.assertFalse(closed["dropped"], "the pump already retired it")
        self.assertFalse(self.rest("/api/subscriptions/close", "POST",
                                   {"subscriptionId": "sub-nope"})["dropped"])
        # an explicit close works on a live one
        long_lived = self.call("sub2", "subscriptions/listen",
                               {"types": ["toolsListChanged"], "maxSeconds": 60, "pollSeconds": 5})
        second = take_subscription_stream(long_lived)
        self.assertEqual(self.rest("/api/subscriptions")["count"], 1)
        self.assertTrue(self.rest("/api/subscriptions/close", "POST",
                                  {"subscriptionId": second["subscriptionId"]})["dropped"])
        self.assertEqual(self.rest("/api/subscriptions")["count"], 0)
        bad = self.call("bad-sub", "subscriptions/listen", {"types": ["madeUpThing"]})
        self.assertEqual(bad["error"]["code"], -32602)
        unknown = self.call("unk-sub", "subscriptions/listen",
                            {"types": ["toolsListChanged", "madeUpThing"]})
        self.assertIn("madeUpThing", unknown["result"]["unknownTypes"])

    def test_streamable_http_subscription_streams_on_the_post_response(self):
        body = {"jsonrpc": "2.0", "id": "sse", "method": "subscriptions/listen",
                "params": {"types": ["resourceSubscriptions"], "maxSeconds": 0.4, "pollSeconds": 0.05},
                "_meta": dict(self.modern)}
        req = urllib.request.Request(
            self.base_url + "/mcp", data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}",
                     "Mcp-Method": "subscriptions/listen",
                     "Accept": "application/json, text/event-stream"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type").split(";")[0], "text/event-stream")
            self.assertTrue(resp.headers.get("X-Arena-Subscription"))
            self.assertIsNone(resp.headers.get("Mcp-Session-Id"),
                              "the 2026-07-28 era removed protocol sessions")
            resp_sub = resp.headers.get("X-Arena-Subscription")
            raw = resp.read().decode("utf-8")
        ack = None
        notes = []
        for line in raw.splitlines():
            if not line.startswith("data: "):
                continue
            obj = json.loads(line[len("data: "):])
            if obj.get("method") is not None:
                notes.append(obj)
            else:
                ack = obj
        self.assertTrue(ack and ack["id"] == "sse", msg=raw[:400])
        self.assertNotIn("_arenaStream", ack["result"],
                         "the transport consumes the marker; the client gets the header")
        self.assertEqual(resp_sub, ack["result"]["subscriptionId"])
        self.assertTrue(notes, msg=raw[:400])
        for note in notes:
            self.assertTrue(note["method"].startswith("notifications/"))
            self.assertIn("io.modelcontextprotocol/subscriptionId", note["params"]["_meta"])
        self.assertEqual(ack["result"]["types"], ["resourceSubscriptions"])
        self.assertTrue(ack["result"]["resources"])

    def test_modern_and_legacy_http_headers_and_session_id(self):
        def post(body, headers=None):
            hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"}
            hdrs.update(headers or {})
            req = urllib.request.Request(self.base_url + "/mcp", data=json.dumps(body).encode("utf-8"),
                                         method="POST", headers=hdrs)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "null"), dict(resp.headers)

        status, discover, hdrs = post({"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                                       "_meta": dict(self.modern)},
                                      {"Mcp-Method": "server/discover"})
        self.assertEqual(status, 200)
        self.assertNotIn("Mcp-Session-Id", hdrs)
        self.assertEqual(discover["result"]["protocolVersion"], "2026-07-28")
        self.assertIn("extensions", discover["result"]["capabilities"])
        self.assertIn("io.modelcontextprotocol/tasks", discover["result"]["capabilities"]["extensions"])
        _, legacy, legacy_hdrs = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                       "params": {}})
        self.assertEqual(legacy_hdrs.get("Mcp-Session-Id"), self.state.session_id)
        self.assertNotIn("resultType", legacy["result"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "_meta": dict(self.modern)},
                 {"Mcp-Method": "tools/call"})
        self.assertEqual(json.loads(ctx.exception.read().decode())["error"]["code"], -32020)

    def test_jobs_carry_the_mcp_call_that_queued_them(self):
        res = self.call("state", "tools/call", {"name": "get_studio_state", "arguments": {}})
        self.assertFalse(res["result"].get("isError"))
        rows = self.rest("/api/jobs?limit=8")
        jobs = rows.get("jobs") or rows.get("recent") or []
        with_provenance = [row for row in jobs if row.get("actor")]
        self.assertTrue(with_provenance, msg=json.dumps(rows)[:400])
        self.assertEqual(with_provenance[0]["actor"].get("principal"), "owner")


class TestV55DiscoveryTunnelAndSecurity(unittest.TestCase):
    """v5.5.0: .well-known Server Cards & RFC 9728, SEP-2243 Base64 headers,
    completions, pagination, resource_link, Origin & body-size guards, and
    Cloudflare QUIC->HTTP/2 tunnel resilience."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-v55-")
        self.token = "v55-owner-secret"
        self.httpd, self.state = create_http_server(
            host="127.0.0.1",
            port=0,
            token=self.token,
            state_dir=self.tmp,
            allowed_origins=["https://allowed.example"],
            max_body_bytes=8192,
        )
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        read_mint = self.state.tokens.create("reader", role="read")
        self.read_token = read_mint["token"]

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self.state.tunnel.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _raw_http(self, path, method="GET", body=None, headers=None):
        hdrs = dict(headers or {})
        data = body if isinstance(body, (bytes, type(None))) else body.encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers)

    def test_well_known_server_card_and_oauth_protected_resource_metadata(self):
        for card_path in ("/.well-known/mcp/server-card.json", "/.well-known/mcp.json"):
            st, raw, hdrs = self._raw_http(card_path)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "*")
            card = json.loads(raw)
            self.assertEqual(card["serverInfo"]["version"], "8.6.5")
            self.assertIn("2026-07-28", card["supportedVersions"])
            self.assertTrue(card["authentication"]["required"])
            self.assertTrue(card["endpoints"]["streamableHttp"].endswith("/mcp"))

        st_oa, raw_oa, _ = self._raw_http("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(st_oa, 200)
        oa = json.loads(raw_oa)
        self.assertEqual(oa["resource"], f"{self.base_url}/mcp")
        self.assertIn("mcp:read", oa["scopes_supported"])
        self.assertEqual(oa["bearer_methods_supported"], ["header"])

        # Unauthenticated /mcp emits RFC 9728 WWW-Authenticate challenge
        st_401, _, hdrs_401 = self._raw_http("/mcp")
        self.assertEqual(st_401, 401)
        self.assertIn("resource_metadata=", hdrs_401.get("WWW-Authenticate", ""))

        # Insufficient scope on admin endpoint emits 403 insufficient_scope challenge
        st_403, _, hdrs_403 = self._raw_http(
            "/api/tokens",
            headers={"Authorization": f"Bearer {self.read_token}"},
        )
        self.assertEqual(st_403, 403)
        self.assertIn('error="insufficient_scope"', hdrs_403.get("WWW-Authenticate", ""))

    def test_origin_guard_body_limits_and_parse_error_regression(self):
        # Cross-origin browser request to /mcp is rejected (DNS-rebinding defense)
        st_bad, _, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Origin": "https://evil.attacker.example",
            },
        )
        self.assertEqual(st_bad, 403)

        # Explicitly allowlisted Origin succeeds and reflects CORS Origin
        st_ok, raw_ok, hdrs_ok = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Origin": "https://allowed.example",
            },
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs_ok.get("Access-Control-Allow-Origin"), "https://allowed.example")
        self.assertIn("WWW-Authenticate", hdrs_ok.get("Access-Control-Expose-Headers", ""))
        self.assertIn("result", json.loads(raw_ok))

        # Regression test: malformed JSON on POST /mcp returns 400 + -32700 (no UnboundLocalError)
        st_parse, raw_parse, hdrs_parse = self._raw_http(
            "/mcp",
            method="POST",
            body=b"{not-valid-json",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "MCP-Protocol-Version": "2026-07-28",
            },
        )
        self.assertEqual(st_parse, 400)
        self.assertEqual(hdrs_parse.get("MCP-Protocol-Version"), "2026-07-28")
        self.assertEqual(json.loads(raw_parse)["error"]["code"], -32700)

        # Oversized body triggers HTTP 413
        oversized = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "pad": "x" * 9000})
        st_413, _, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=oversized,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_413, 413)

    def test_chunked_and_expect_100_continue_bodies_are_refused_not_emptied(self):
        """P1-B5: `_read_body_raw` returned `b""` whenever Content-Length was
        missing, so a chunked POST reached the routes as `{}` — a confusing 400 on
        some routes and a *silent no-op* on others. And `Expect: 100-continue` was
        answered `100` unconditionally, so an oversized body was uploaded in full
        before the cap rejected it."""
        def raw_request(head: bytes, body: bytes = b"") -> str:
            with socket.create_connection(("127.0.0.1", self.port), timeout=15) as sock:
                sock.sendall(head + body)
                blobs = []
                while True:
                    try:
                        blob = sock.recv(65536)
                    except (TimeoutError, OSError):
                        break
                    if not blob:
                        break
                    blobs.append(blob)
                return b"".join(blobs).decode("utf-8", "replace")

        auth = f"Authorization: Bearer {self.token}\r\n".encode("ascii")

        # 1. A chunked body is refused with 411 and a message that names it.
        head = (b"POST /api/jobs HTTP/1.1\r\nHost: 127.0.0.1\r\n" + auth +
                b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n")
        chunk = b'{"type":"ping","note":"chunked-probe"}'
        reply = raw_request(head, b"%x\r\n%s\r\n0\r\n\r\n" % (len(chunk), chunk))
        self.assertIn("411", reply.split("\r\n", 1)[0], reply[:240])
        self.assertIn("chunked", reply)
        with self.state.lock:
            self.assertEqual([j for j in self.state.jobs.values()
                              if j.get("note") == "chunked-probe"], [],
                             "a chunked body must never become a silent no-op job")

        # 2. `Expect: 100-continue` over the cap is refused before the body.
        oversized = json.dumps({"jsonrpc": "2.0", "id": "big", "method": "ping",
                                "pad": "x" * 9000}).encode("utf-8")
        head = (b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n" + auth +
                b"Content-Type: application/json\r\nExpect: 100-continue\r\n" +
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(oversized))
        reply = raw_request(head, oversized)
        self.assertIn("413", reply.split("\r\n", 1)[0], reply[:240])

        # 3. Under the cap the interim 100 still arrives, then the real answer.
        payload = json.dumps({"jsonrpc": "2.0", "id": "e100", "method": "ping"}).encode("utf-8")
        head = (b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n" + auth +
                b"Content-Type: application/json\r\nExpect: 100-continue\r\n" +
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload))
        reply = raw_request(head, payload)
        self.assertIn("100 Continue", reply.split("\r\n", 1)[0], reply[:240])
        self.assertIn("HTTP/1.1 200", reply, reply[:300])

        # 4. A malformed Content-Length with Expect is a 400, not a guess.
        head = (b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n" + auth +
                b"Expect: 100-continue\r\nContent-Length: twelve\r\n"
                b"Connection: close\r\n\r\n")
        reply = raw_request(head)
        self.assertIn("400", reply.split("\r\n", 1)[0], reply[:240])

    def test_concurrent_requests_are_bounded_and_refused_with_503(self):
        """P1-B5: `ThreadingHTTPServer` spawned a thread per connection with no
        ceiling. Saturation is now refused immediately instead of growing without
        bound — and the live server really is the bounded one."""
        httpd = self.httpd
        self.assertIsInstance(httpd, bridge_server.BoundedThreadingHTTPServer)
        self.assertGreaterEqual(httpd.max_concurrent, 4)

        class FakeSocket:
            """Stands in for an accepted connection: `shutdown_request` closes it."""

            def __init__(self):
                self.sent = b""
                self.closed = False

            def sendall(self, blob):
                self.sent += blob

            def shutdown(self, _how):
                pass

            def close(self):
                self.closed = True

        drained = 0
        try:
            for _ in range(httpd.max_concurrent):
                self.assertTrue(httpd._inflight.acquire(blocking=False),
                                "the permit count does not match max_concurrent")
                drained += 1
            sock = FakeSocket()
            before = httpd.rejected_connections
            httpd.process_request(sock, ("203.0.113.7", 4242))
            self.assertEqual(httpd.rejected_connections, before + 1)
            self.assertIn(b"503 Service Unavailable", sock.sent)
            self.assertIn(b"Retry-After: 1", sock.sent)
            self.assertIn(b"concurrent-request limit", sock.sent)
            self.assertTrue(sock.closed, "a refused connection must be closed, not left half-open")
            kinds = [e["kind"] for e in self.state.telemetry.events.since(0, 200).get("events") or []]
            self.assertIn("http.saturated", kinds)
        finally:
            for _ in range(drained):
                httpd._inflight.release()

        # And with a permit free, a real request is served again.
        st, _, _ = self._raw_http("/api/health")
        self.assertEqual(st, 200)

    def test_sep2243_base64_headers_stateless_405_and_version_errors(self):
        from mcp_core import decode_mcp_header_value, encode_mcp_header_value

        non_ascii = "studio://scripts/Café"
        encoded = encode_mcp_header_value(non_ascii)
        self.assertTrue(encoded.startswith("=?base64?"))
        self.assertEqual(decode_mcp_header_value(encoded), non_ascii)
        self.assertEqual(encode_mcp_header_value("mcp://server-card.json"), "mcp://server-card.json")

        # Valid SEP-2243 headers on resources/read for mcp://server-card.json
        st_card, raw_card, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "resources/read",
                "params": {"uri": "mcp://server-card.json"},
            }),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "resources/read",
                "Mcp-Name": "mcp://server-card.json",
            },
        )
        self.assertEqual(st_card, 200)
        card_body = json.loads(json.loads(raw_card)["result"]["contents"][0]["text"])
        self.assertEqual(card_body["serverInfo"]["version"], "8.6.5")

        # Malformed =?base64?...?= sentinel -> 400 + -32020
        st_bad_b64, raw_bad_b64, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Name": "=?base64?%%%not-base64%%%?=",
            },
        )
        self.assertEqual(st_bad_b64, 400)
        self.assertEqual(json.loads(raw_bad_b64)["error"]["code"], -32020)

        # Header MCP-Protocol-Version vs _meta protocolVersion mismatch -> 400 + -32020
        st_ver_mis, raw_ver_mis, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/list",
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2025-06-18"},
            }),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "MCP-Protocol-Version": "2026-07-28",
            },
        )
        self.assertEqual(st_ver_mis, 400)
        self.assertEqual(json.loads(raw_ver_mis)["error"]["code"], -32020)

        # Unsupported protocol version -> HTTP 400 + -32022 with requested & supported
        st_unsup, raw_unsup, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/list"}),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "MCP-Protocol-Version": "2099-01-01",
            },
        )
        self.assertEqual(st_unsup, 400)
        err_unsup = json.loads(raw_unsup)["error"]
        self.assertEqual(err_unsup["code"], -32022)
        self.assertEqual(err_unsup["data"]["requested"], "2099-01-01")
        self.assertIn("2026-07-28", err_unsup["data"]["supported"])

        # DELETE /mcp and GET /mcp SSE return 405 in 2026-07-28, while legacy GET /mcp SSE flushes : connected
        st_del, _, _ = self._raw_http("/mcp", method="DELETE", headers={"MCP-Protocol-Version": "2026-07-28"})
        self.assertEqual(st_del, 405)
        st_sse_mod, _, _ = self._raw_http(
            "/mcp",
            headers={
                "Authorization": f"Bearer {self.token}",
                "MCP-Protocol-Version": "2026-07-28",
                "Accept": "text/event-stream",
            },
        )
        self.assertEqual(st_sse_mod, 405)
        st_sse_leg, raw_sse_leg, _ = self._raw_http(
            "/mcp?maxSeconds=0.2",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "text/event-stream",
            },
        )
        self.assertEqual(st_sse_leg, 200)
        self.assertIn(": connected", raw_sse_leg)

    def test_completions_cursor_pagination_titles_and_resource_links(self):
        # Seed a bus agent so completion/complete returns live values
        self.state.bus.handle({"action": "register", "name": "CompAgent", "role": "qa"})

        def rpc(method, params=None):
            st, raw, _ = self._raw_http(
                "/mcp",
                method="POST",
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.token}",
                    "MCP-Protocol-Version": "2026-07-28",
                },
            )
            self.assertEqual(st, 200, raw)
            return json.loads(raw)

        comp_agent = rpc("completion/complete", {
            "ref": {"type": "ref/prompt", "name": "multi_agent_handoff"},
            "argument": {"name": "agentName", "value": "Comp"},
        })
        self.assertEqual(comp_agent["result"]["resultType"], "complete")
        self.assertIn("CompAgent", comp_agent["result"]["completion"]["values"])

        comp_goal = rpc("completion/complete", {
            "ref": {"type": "ref/prompt", "name": "safe_module_edit"},
            "argument": {"name": "goal", "value": "strict"},
        })
        self.assertTrue(any("strict" in v for v in comp_goal["result"]["completion"]["values"]))

        comp_skill = rpc("completion/complete", {
            "ref": {"type": "ref/resource", "uri": "skill://{name}"},
            "argument": {"name": "name", "value": "roblox-stud"},
        })
        self.assertIn("roblox-stud-ui-design", comp_skill["result"]["completion"]["values"])

        bad_comp = rpc("completion/complete", {
            "ref": {"type": "ref/prompt", "name": "no_such_prompt"},
            "argument": {"name": "x", "value": ""},
        })
        self.assertEqual(bad_comp["error"]["code"], -32602)

        # Pagination + titles on resources/list
        page1 = rpc("resources/list", {"limit": 5})["result"]
        self.assertEqual(len(page1["resources"]), 5)
        self.assertTrue(all(r.get("title") for r in page1["resources"]))
        self.assertIn("nextCursor", page1)
        page2 = rpc("resources/list", {"limit": 5, "cursor": page1["nextCursor"]})["result"]
        self.assertEqual(len(page2["resources"]), 5)
        self.assertTrue({r["uri"] for r in page1["resources"]}.isdisjoint({r["uri"] for r in page2["resources"]}))

        # apply_skill appends resource_link after content[0]
        applied = rpc("tools/call", {"name": "apply_skill", "arguments": {"name": "roblox-stud-ui-design"}})["result"]
        self.assertGreaterEqual(len(applied["content"]), 2)
        self.assertEqual(applied["content"][0]["type"], "text")
        self.assertEqual(applied["content"][1]["type"], "resource_link")
        self.assertEqual(applied["content"][1]["uri"], "skill://roblox-stud-ui-design")

    def test_tunnel_quic_to_http2_fallback_named_edge_and_strict_probe(self):
        from tunnel_manager import TunnelManager

        # 1. Stopped tunnel keeps lastKnownUrl separate from publicUrl
        state_dir = Path(self.tmp) / "tun-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "tunnel.json").write_text(json.dumps({
            "lastKnownUrl": "https://old-dead-url.trycloudflare.com",
            "urlVerification": "public-health-v1",
            "verifiedBridgeVersion": "8.6.5",
            "flavor": "cloudflared",
        }), encoding="utf-8")
        mgr = TunnelManager(port=self.port, state_dir=state_dir)
        initial = mgr.status()
        self.assertIsNone(initial["publicUrl"])
        self.assertEqual(initial["lastKnownUrl"], "https://old-dead-url.trycloudflare.com")
        self.assertIsNone(initial["mcpUrl"])

        # 2. Automatic QUIC -> http2 fallback when UDP is blocked
        args_log = state_dir / "cf-args.log"
        fake_cf = state_dir / "fake-cf"
        fake_cf.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            f"open({str(args_log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if 'http2' not in sys.argv:\n"
            "    print('ERR failed to dial to edge with quic: timeout: no recent network activity', flush=True)\n"
            "    sys.exit(1)\n"
            f"print('INF |  http://127.0.0.1:{self.port}  |', flush=True)\n"
            "print('INF |  https://fallback-http2-test.trycloudflare.com  |', flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        os.chmod(fake_cf, 0o755)

        mgr_fb = TunnelManager(port=self.port, binary=str(fake_cf), flavor="cloudflared", protocol="auto", state_dir=state_dir)
        try:
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response()):
                mgr_fb.start()
                deadline = time.time() + 8.0
                while time.time() < deadline and mgr_fb.public_url != "https://fallback-http2-test.trycloudflare.com":
                    time.sleep(0.1)
                st_fb = mgr_fb.status()
                self.assertEqual(st_fb["state"], "online")
                self.assertEqual(st_fb["activeProtocol"], "http2")
                self.assertEqual(st_fb["wellKnownMcp"], "https://fallback-http2-test.trycloudflare.com/.well-known/mcp/server-card.json")
                recorded = args_log.read_text(encoding="utf-8").splitlines()
                self.assertGreaterEqual(len(recorded), 2)
                self.assertNotIn("--protocol http2", recorded[0])
                self.assertIn("--protocol http2", recorded[-1])
        finally:
            mgr_fb.stop()
            self.assertIsNone(mgr_fb.status()["publicUrl"])
            self.assertEqual(mgr_fb.status()["lastKnownUrl"], "https://fallback-http2-test.trycloudflare.com")

        # 3. Strict JSON health probe rejects HTML 200 error pages & accepts real bridge /api/health
        mgr_probe = TunnelManager(port=self.port, public_url=self.base_url, state_dir=state_dir)
        good_probe = mgr_probe.probe()
        self.assertTrue(good_probe["ok"])
        self.assertEqual(good_probe["bridgeVersion"], "8.6.5")

    def test_tunnel_latency_window_url_history_and_jitter(self):
        from tunnel_manager import TunnelManager, URL_HISTORY_LIMIT, LATENCY_WINDOW

        # Nearest-rank p50/p95 over a rolling window, plus min/avg/max.
        mgr = TunnelManager(port=self.port, state_dir=self.tmp, probe_on_connect=False)
        for ms in (30.0, 10.0, 40.0, 20.0, 100.0):
            mgr._record_latency_unlocked(ms)
        stats = mgr.status()["health"]["latency"]
        self.assertEqual(stats["samples"], 5)
        self.assertEqual(stats["minMs"], 10.0)
        self.assertEqual(stats["avgMs"], 40.0)
        self.assertEqual(stats["p50Ms"], 30.0)
        self.assertEqual(stats["p95Ms"], 100.0)
        self.assertEqual(stats["maxMs"], 100.0)

        # The window is bounded.
        for _ in range(LATENCY_WINDOW + 5):
            mgr._record_latency_unlocked(1.0)
        self.assertEqual(mgr.status()["health"]["latency"]["samples"], LATENCY_WINDOW)

        # Simulate verified candidate promotions to exercise the persisted,
        # capped history without reaching an external network.
        for i in range(URL_HISTORY_LIMIT + 3):
            with mgr.lock:
                mgr.candidate_url = f"https://quick-{i}.trycloudflare.com"
                mgr._set_url_unlocked(mgr.candidate_url)
            mgr._persist_url()
        hist = mgr.status()["urlHistory"]
        self.assertEqual(len(hist), URL_HISTORY_LIMIT)
        self.assertEqual(hist[-1]["url"], f"https://quick-{URL_HISTORY_LIMIT + 2}.trycloudflare.com")
        for entry in hist:
            self.assertEqual(entry["count"], 1)
            self.assertIn("firstSeen", entry)
            self.assertIn("lastSeen", entry)
        mgr.stop()

        # A fresh supervisor recovers the history from tunnel.json.
        reloaded = TunnelManager(port=self.port, state_dir=self.tmp, probe_on_connect=False)
        recovered = reloaded.status()["urlHistory"]
        self.assertEqual(len(recovered), URL_HISTORY_LIMIT)
        self.assertEqual(recovered[-1]["url"], f"https://quick-{URL_HISTORY_LIMIT + 2}.trycloudflare.com")
        reloaded.stop()

        # The history action reports the same view plus the health snapshot.
        view = mgr.handle({"action": "history"})
        self.assertEqual(view["urlHistory"], mgr.status()["urlHistory"])
        self.assertIn("health", view)
        self.assertIn("lastKnownUrl", view)
        self.assertIn("urlChanges", view)

        # Restart backoff is decorrelated by +/-25% (never exceeding the cap).
        jittered = TunnelManager(port=self.port, state_dir=self.tmp, max_backoff=30.0,
                                 probe_on_connect=False)
        for _ in range(300):
            value = jittered._jittered_backoff(8.0)
            self.assertGreaterEqual(value, 6.0)
            self.assertLessEqual(value, 10.0)
        self.assertLessEqual(jittered._jittered_backoff(1000.0), 30.0)

    def test_tunnel_named_edge_registration_records_history(self):
        from tunnel_manager import TunnelManager

        fake = os.path.join(self.tmp, "fake-named-cf")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import time\n"
                "print('INF Registered tunnel connection connIndex=0 location=fra protocol=http2', flush=True)\n"
                "time.sleep(30)\n"
            )
        os.chmod(fake, 0o755)
        token = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="
        pending = TunnelManager(port=self.port, binary=fake, flavor="cloudflared",
                                named_token=token, name="mcp.example.com",
                                state_dir=Path(self.tmp) / "named-pending",
                                probe_on_connect=False)
        try:
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response(version="7.0.1")):
                pending.start()
                deadline = time.time() + 5
                while time.time() < deadline and not pending.status()["health"]["probes"]:
                    time.sleep(0.05)
                status = pending.status()
                self.assertTrue(status["urlVerificationPending"])
                self.assertIsNone(status["publicUrl"])
                self.assertIsNone(status["mcpEndpoint"])
                self.assertIsNone(status["mcpUrl"])
                self.assertEqual(status["name"], "mcp.example.com",
                                 "the operator-provided tunnel label remains metadata")
                self.assertFalse(pending.state_path.exists())
        finally:
            pending.stop()

        mgr = TunnelManager(port=self.port, binary=fake, flavor="cloudflared",
                            named_token=token, name="mcp.example.com",
                            state_dir=self.tmp, probe_on_connect=False)
        try:
            with mock.patch("tunnel_manager.urllib.request.urlopen",
                            return_value=_mock_tunnel_health_response()):
                mgr.start()
                deadline = time.time() + 8.0
                while time.time() < deadline and mgr.status()["state"] != "online":
                    time.sleep(0.1)
                status = mgr.status()
                self.assertEqual(status["state"], "online")
                self.assertEqual(status["publicUrl"], "https://mcp.example.com")
                hist = status["urlHistory"]
                self.assertEqual([e["url"] for e in hist], ["https://mcp.example.com"])
                # Named-tunnel adoption goes through the same verified persistence
                # path as scraped URLs, so tunnel.json carries the history too.
                saved = json.loads((Path(self.tmp) / "tunnel.json").read_text(encoding="utf-8"))
                self.assertEqual([e["url"] for e in saved.get("urlHistory", [])],
                                 ["https://mcp.example.com"])
                self.assertEqual(saved.get("verifiedBridgeVersion"), "8.6.5")
        finally:
            mgr.stop()

    def test_tunnel_named_token_is_redacted_from_logs(self):
        from tunnel_manager import TunnelManager
        token = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="
        mgr = TunnelManager(port=self.port, flavor="cloudflared", named_token=token,
                            state_dir=self.tmp, probe_on_connect=False)
        mgr._append_log_unlocked(f"INF registered tunnel connector with token {token}")
        mgr._append_log_unlocked(f"INF received request to start tunnel {token}")
        mgr._append_log_unlocked("INF unrelated line, no credentials here")
        joined = "\n".join(mgr.status()["logTail"])
        self.assertNotIn(token, joined)
        self.assertEqual(joined.count("[redacted-token]"), 2)
        self.assertIn("unrelated line", joined)

    def test_tunnel_probe_version_match_history_over_http_and_readonly_mcp(self):
        import mcp_core
        from tunnel_manager import TunnelManager

        mgr = TunnelManager(port=self.port, public_url=self.base_url, state_dir=self.tmp,
                            probe_on_connect=False)
        snapshot = mgr.probe()
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["probes"], 1)
        self.assertTrue(snapshot["versionMatch"])
        self.assertIsNotNone(snapshot["lastOkAt"])
        self.assertEqual(snapshot["latency"]["samples"], 1)

        # GET /api/tunnel flows the new fields to dashboards.
        st, raw, _ = self._raw_http("/api/tunnel",
                                    headers={"Authorization": f"Bearer {self.read_token}"})
        self.assertEqual(st, 200)
        payload = json.loads(raw)
        self.assertIn("urlHistory", payload)
        self.assertIn("latency", payload["health"])

        # POST {"action": "history"} needs only the read scope.
        st_h, raw_h, _ = self._raw_http(
            "/api/tunnel",
            method="POST",
            body=json.dumps({"action": "history"}),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.read_token}"},
        )
        self.assertEqual(st_h, 200)
        hist_payload = json.loads(raw_h)
        self.assertIn("urlHistory", hist_payload)
        self.assertIn("health", hist_payload)

        # tunnel_history is advertised on bridge_ops and treated as read-only.
        spec = next(s for s in mcp_core.TOOL_SPECS if s["name"] == "bridge_ops")
        self.assertIn("tunnel_history", spec["inputSchema"]["properties"]["action"]["enum"])
        self.assertTrue(mcp_core.is_tool_call_read_only("bridge_ops", {"action": "tunnel_history"}))

    def test_setup_token_chmod_http_mcp_config_and_operator_scripts(self):
        import setup as bridge_setup
        import importlib.util

        # Verify 0o600 permissions on recovered bridge.token and HTTP .mcp.json writer
        sub_tmp = Path(self.tmp) / "setup-check"
        plugins = sub_tmp / "Plugins"
        tok_file = sub_tmp / "bridge.token"
        orig_tok = bridge_setup.TOKEN_FILE
        try:
            bridge_setup.TOKEN_FILE = tok_file
            bridge_setup.install_plugin("chmodsecret112233", 8077, explicit_dir=plugins)
            recovered = bridge_setup.get_token(rotate=False, explicit_dir=plugins)
            self.assertEqual(recovered, "chmodsecret112233")
            if os.name != "nt":
                mode = tok_file.stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)
            mcp_http_file = bridge_setup.write_mcp_config(
                sub_tmp,
                port=self.port,
                read_only=False,
                transport="http",
                public_url="https://mcp.example.com",
                token="chmodsecret112233",
            )
            cfg = json.loads(mcp_http_file.read_text(encoding="utf-8"))
            self.assertEqual(cfg["mcpServers"]["roblox-studio"]["type"], "http")
            self.assertEqual(cfg["mcpServers"]["roblox-studio"]["url"], "https://mcp.example.com/mcp")
            self.assertEqual(
                cfg["mcpServers"]["roblox-studio"]["headers"]["Authorization"],
                "Bearer chmodsecret112233",
            )
            vscode_http = json.loads(
                (sub_tmp / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
            vs_http = vscode_http["servers"]["roblox-studio"]
            self.assertEqual(vs_http["type"], "http")
            self.assertEqual(vs_http["url"], "https://mcp.example.com/mcp")
            self.assertEqual(vs_http["headers"]["Authorization"],
                             "Bearer chmodsecret112233")
        finally:
            bridge_setup.TOKEN_FILE = orig_tok

        # Verify drill_studio_kill.reaped_total handles list-typed /api/metrics counters
        self.state.telemetry.metrics.inc("bridge_jobs_reaped_total", 3)
        drill_path = HERE.parent / "jobs" / "drill_studio_kill.py"
        spec = importlib.util.spec_from_file_location("drill_studio_kill", drill_path)
        drill_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drill_mod)
        self.assertEqual(drill_mod.reaped_total(self.base_url, self.token), 3)

        # Verify measure_tunnel_latency.py refuses to invent a measurement: this bridge has
        # no Studio peer, and before v6.1.0 the MCP transport still exited 0 with a latency
        # table, because the bridge's own "no peer" reply was timed as if Studio had
        # answered. The benchmarking of a *successful* /mcp call is covered against a fake
        # bridge in TestV5OpsPlatform.test_latency_script_measures_percentiles_and_reports_auth_errors.
        lat_script = HERE.parent / "jobs" / "measure_tunnel_latency.py"
        lat_run = subprocess.run(
            [
                sys.executable,
                str(lat_script),
                "--url",
                f"local={self.base_url}",
                "--token",
                self.token,
                "--transport",
                "mcp",
                "--tools",
                "get_studio_state",
                "--runs",
                "2",
                "--warmup",
                "0",
                "--markdown",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(lat_run.returncode, 3, lat_run.stdout + lat_run.stderr)
        self.assertIn("no Studio peer", lat_run.stderr)
        self.assertIn("nothing to time", lat_run.stderr)
        self.assertNotIn("| Tool |", lat_run.stdout)

    def test_viewport_3d_string_properties_zbuffer_and_preview_endpoint(self):
        from image_pipeline import decode_any_to_rgba
        from scene_auditor import audit_3d_hierarchy
        from viewport_renderer import _compute_auto_camera, collect_parts_from_tree, render_scene_png

        # 1. String-only properties (as emitted by ArenaBridge.lua descendants without structuredProperties)
        string_tree = {
            "name": "Workspace",
            "className": "Workspace",
            "children": [
                {
                    "name": "Baseplate",
                    "className": "Part",
                    "properties": {
                        "Size": "2048, 16, 2048",
                        "Position": "0, -8, 0",
                        "CFrame": "0, -8, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1",
                        "Color": "0.22, 0.25, 0.30",
                        "Anchored": "true",
                    },
                },
                {
                    "name": "RedBarn",
                    "className": "Model",
                    "children": [
                        {
                            "name": "BarnWall",
                            "className": "Part",
                            "properties": {
                                "Size": "18, 12, 18",
                                "Position": "-6, 6, -8",
                                "CFrame": "-6, 6, -8, 1, 0, 0, 0, 1, 0, 0, 0, 1",
                                "Color": "0.92, 0.16, 0.14",
                                "Anchored": "true",
                            },
                        },
                        {
                            "name": "BarnRoof",
                            "className": "WedgePart",
                            "properties": {
                                "Size": "20, 6, 20",
                                "Position": "-6, 15, -8",
                                "Orientation": "0, 90, 0",
                                "BrickColor": "Bright yellow",
                                "Anchored": "true",
                            },
                        },
                    ],
                },
                {
                    "name": "ArchivedPalette",
                    "className": "Part",
                    "properties": {
                        "Size": "10, 2, 10",
                        "Position": "1600, -400, 1600",
                        "Color": "0.5, 0.5, 0.5",
                        "Anchored": "false",
                    },
                },
            ],
        }
        parts = collect_parts_from_tree(string_tree)
        self.assertEqual(len(parts), 4)
        barn = next(p for p in parts if p["name"] == "BarnWall")
        self.assertEqual(barn["size"], (18.0, 12.0, 18.0))
        self.assertEqual(barn["pos"], (-6.0, 6.0, -8.0))
        self.assertGreater(barn["color"][0], 200)
        self.assertEqual(barn["modelName"], "RedBarn")

        # 2. Outlier-resistant auto camera frames main build instead of 1600-stud ArchivedPalette
        for extra_i in range(5):
            parts.append({
                "name": f"Plot{extra_i}",
                "path": f"Workspace.Plot{extra_i}",
                "className": "Part",
                "modelName": None,
                "pos": (float(extra_i * 6), 1.0, 4.0),
                "size": (5.0, 1.0, 5.0),
                "axes": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
                "color": (90, 180, 90),
                "transparency": 0.0,
                "neon": False,
                "shape": "Block",
                "isGround": False,
            })
        _, look_at, _ = _compute_auto_camera(parts, "perspective")
        self.assertLess(abs(look_at[0]), 60.0)
        self.assertLess(abs(look_at[2]), 60.0)

        # 3. Z-buffer ensures giant Baseplate never paints over the RedBarn standing on top of it
        png_bytes, meta = render_scene_png(string_tree, width=480, height=270, include_hud=False, show_grid=True)
        w, h, rgba = decode_any_to_rgba(png_bytes)
        self.assertEqual((w, h), (480, 270))
        red_pixels = sum(
            1 for i in range(0, len(rgba), 4)
            if rgba[i] > 150 and rgba[i + 1] < 80 and rgba[i + 2] < 80
        )
        self.assertGreater(red_pixels, 150, "RedBarn must not be occluded by giant Baseplate")

        # 4. 3D scene auditor parses string properties accurately
        audit_rep = audit_3d_hierarchy(string_tree)
        self.assertEqual(audit_rep["totalPartsAudited"], 4)
        self.assertTrue(any(iss["code"] == "UNANCHORED_PART" for iss in audit_rep["issues"]))

        # 5. Dashboard /api/kit/viewport-preview endpoint serves live & showcase 3D viewports
        for src in ("studio:Workspace", "showcase:starter_village", "showcase:horror_cabin", "showcase:horror_nightloop", "dungeon:seeded", "prefab:world_safe_room_shelter"):
            code, raw_body, _ = self._raw_http(f"/api/kit/viewport-preview?source={src}&preset=iso_ne&width=360&height=220")
            body = json.loads(raw_body)
            self.assertEqual(code, 200, src)
            self.assertTrue(body["ok"], src)
            self.assertTrue(body["imageBase64"], src)
            self.assertGreater(body["meta"]["partsRendered"], 0, src)
            self.assertIn("audit", body, src)

    def test_v6_plugin_dashboard_and_playtest_stop_reliability(self):
        # 1. Verify /api/plugin/download serves pre-baked ArenaBridge.lua v6.1.0 with a
        #    *dedicated* token (never the owner credential) & DockWidget UI.
        st_dl, raw_dl, hdrs_dl = self._raw_http(
            "/api/plugin/download",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_dl, 200)
        self.assertIn("ArenaBridge.lua", hdrs_dl.get("Content-Disposition", ""))
        self.assertIn('local PLUGIN_VERSION = "8.6.5"', raw_dl)
        self.assertIn("ArenaBridgeDashboardV6", raw_dl)
        # v6.1.0 (P0-S2): the owner token must not appear anywhere in the download.
        self.assertNotIn(self.token, raw_dl)
        baked = re.search(r'local BRIDGE_TOKEN = "([^"]*)"', raw_dl)
        self.assertIsNotNone(baked, "the plugin must still carry a usable credential")
        self.assertTrue(baked.group(1).startswith("arb_"), baked.group(1)[:12])
        # ...and that credential is a real, separately-revocable write token.
        st_probe, _, _ = self._raw_http(
            "/api/poll?peer=probe-peer&dm=edit&place=TestPlace&placeId=99&pv=6.1.0&wait=0",
            headers={"Authorization": f"Bearer {baked.group(1)}"},
        )
        self.assertEqual(st_probe, 200, "the minted plugin token must authenticate")
        minted = [r for r in self.state.tokens.list()["tokens"]
                  if r["label"].startswith("plugin-download:")]
        self.assertEqual(len(minted), 1)
        self.assertEqual(minted[0]["role"], "write")
        # A read-scoped token cannot download the plugin at all.
        st_ro, raw_ro, _ = self._raw_http(
            "/api/plugin/download", headers={"Authorization": f"Bearer {self.read_token}"}
        )
        self.assertEqual(st_ro, 403)
        self.assertNotIn(self.token, raw_ro)

        # 2. Simulate an outdated v4.0.0 edit peer + a live server play peer, verify /api/plugin-status detects it
        self._raw_http(
            "/api/poll?peer=edit-legacy-peer&dm=edit&place=TestPlace&placeId=99&pv=4.0.0&wait=0",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self._raw_http(
            "/api/poll?peer=srv-ghost-peer&dm=server&place=TestPlace&placeId=99&pv=6.0.0&hasClient=1&players=1&wait=0",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        st_ps, raw_ps, _ = self._raw_http(
            "/api/plugin-status",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_ps, 200)
        ps = json.loads(raw_ps)
        self.assertTrue(ps["ok"])
        self.assertEqual(ps["bundledPluginVersion"], "8.6.5")
        self.assertGreaterEqual(ps["outdatedPeerCount"], 1)
        self.assertTrue(ps["playtestState"]["playtestActive"])

        # 3. Verify /api/poll?goodbye=1 immediately evicts a unloading playtest peer
        st_gb, raw_gb, _ = self._raw_http(
            "/api/poll?peer=srv-ghost-peer&dm=server&place=TestPlace&placeId=99&pv=6.0.0&goodbye=1",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_gb, 200)
        self.assertTrue(json.loads(raw_gb)["goodbye"])

        st_peers, raw_peers, _ = self._raw_http(
            "/api/peers",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        peers_after_gb = json.loads(raw_peers)["peers"]
        srv_row = next(p for p in peers_after_gb if p["peerId"] == "srv-ghost-peer")
        self.assertFalse(srv_row["online"], "goodbye=1 must immediately mark runtime peer offline")

        # 4. Verify POST /api/playtest/force-stop evicts any remaining runtime peers & cancels queued server jobs
        self._raw_http(
            "/api/poll?peer=srv-stuck-peer&dm=server&place=TestPlace&placeId=99&pv=6.0.0&wait=0",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        st_fs, raw_fs, _ = self._raw_http(
            "/api/playtest/force-stop",
            method="POST",
            body=json.dumps({"action": "evict_only", "reason": "unit_test_force_stop"}),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_fs, 200)
        fs_body = json.loads(raw_fs)
        self.assertTrue(fs_body["ok"])
        self.assertGreaterEqual(fs_body["evictedPeers"], 1)

    def test_direct_live_chat_web_ui_deslop_and_mesh_priority(self):
        from mcp_core import apply_skill_helper, skill_references_helper
        # 1. Verify all 10 new skills and their reference docs are discoverable & readable
        for sk_name, ref_path in (
            ("vfx-and-particles", "references/vfx-libraries-and-flipbooks.md"),
            ("sfx-and-spatial-audio", "references/sfx-libraries-and-layered-audio.md"),
            ("ui-web-and-dashboard-import", "references/web-html-svg-to-roblox-ui.md"),
            ("de-slop-and-visual-clarity", "references/anti-slop-checklist.md"),
            ("mesh-first-3d-building", "references/mesh-catalog-and-kitbashing.md"),
            ("combat-and-hitboxes", "references/spatial-hitbox-and-combo-patterns.md"),
            ("npc-ai-and-pathfinding", "references/pathfinding-and-state-machines.md"),
            ("camera-and-cinematics", "references/camera-rigs-and-springs.md"),
            ("procedural-world-and-kitbashing", "references/modular-kitbashing-and-terrain.md"),
            ("multiplayer-replication-and-netguard", "references/remote-security-and-replication.md"),
        ):
            sk = apply_skill_helper(sk_name)
            self.assertIn("instructions", sk)
            self.assertGreater(len(sk["instructions"]), 200)
            ref = skill_references_helper(sk_name, "read", ref_path)
            self.assertGreater(len(ref["content"]), 100)

        # 2. Operator posts a Direct Live Chat directive via POST /api/chat
        st_chat, raw_chat, _ = self._raw_http(
            "/api/chat",
            method="POST",
            body=json.dumps({
                "action": "send",
                "role": "operator",
                "sender": "HumanDirector",
                "text": "Prioritize 3D meshes for the portal shrine and import the HUD from the web.",
                "pinned": True,
            }),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_chat, 200)
        chat_post = json.loads(raw_chat)
        self.assertTrue(chat_post["ok"])
        op_msg_id = chat_post["message"]["id"]
        self.assertFalse(chat_post["message"]["deliveredToAgent"])

        # 3. Next MCP tool call (e.g. get_studio_state) automatically receives the operator message!
        st_mcp, raw_mcp, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": "live-chat-piggyback",
                "method": "tools/call",
                "params": {"name": "get_studio_state", "arguments": {}},
            }),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_mcp, 200)
        mcp_resp = json.loads(raw_mcp)
        result_obj = mcp_resp["result"]
        self.assertIn("LIVE OPERATOR DIRECT CHAT", result_obj["content"][0]["text"])
        structured = result_obj["structuredContent"]
        self.assertIn("operatorLiveChat", structured)
        self.assertEqual(structured["operatorLiveChat"]["unreadMessages"][0]["id"], op_msg_id)

        # 4. Agent replies via operator_chat(action='reply') and GET /api/chat confirms repliedByAgent
        st_rep, raw_rep, _ = self._raw_http(
            "/mcp",
            method="POST",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": "live-chat-reply",
                "method": "tools/call",
                "params": {
                    "name": "operator_chat",
                    "arguments": {
                        "action": "reply",
                        "message": "Acknowledged! Spawning 3D mesh shrine and importing Web HUD now.",
                        "replyTo": op_msg_id,
                    },
                },
            }),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_rep, 200)
        reply_out = json.loads(raw_rep)["result"]["structuredContent"]
        self.assertTrue(reply_out["ok"])

        st_hist, raw_hist, _ = self._raw_http(
            "/api/chat?limit=20",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_hist, 200)
        hist = json.loads(raw_hist)
        op_entry = next(m for m in hist["messages"] if m["id"] == op_msg_id)
        self.assertTrue(op_entry["deliveredToAgent"])
        self.assertTrue(op_entry["repliedByAgent"])

        # 5. Verify POST /api/ui/import-web endpoint works for Dashboard Web UI import
        st_ui, raw_ui, _ = self._raw_http(
            "/api/ui/import-web",
            method="POST",
            body=json.dumps({
                "preset": "shop_grid",
                "guiName": "DashboardImportedShop",
                "deSlop": True,
                "installInStudio": False,
            }),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_ui, 200)
        ui_body = json.loads(raw_ui)
        self.assertTrue(ui_body["ok"])
        self.assertGreaterEqual(ui_body["elementsConverted"], 1)

        # 6. Verify POST /api/ui/export-web round-trip exports ScreenGui tree to Web HTML/Tailwind
        st_exp, raw_exp, _ = self._raw_http(
            "/api/ui/export-web",
            method="POST",
            body=json.dumps({
                "tree": ui_body["screenGuiTree"][0],
                "deSlop": True,
            }),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_exp, 200)
        exp_body = json.loads(raw_exp)
        self.assertTrue(exp_body["ok"])
        self.assertIn("<button", exp_body["html"])


class TestV61SecurityHardening(unittest.TestCase):
    """v6.1.0 P0: the six findings from `handoff/NEXT-AGENT-6.1.md` §2.

    Every assertion here was written against a *reproduced* failure (the §11
    snippets), so each one names the bug it closes. Several are paired with a
    negative control — the same check run against the pre-6.1.0 behaviour — so a
    passing test cannot be vacuous.
    """

    OWNER = "owner-secret-6.1.0"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="arena-v61-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=0, token=cls.OWNER, state_dir=cls.tmp,
            require_confirm="all", confirm_ttl_seconds=120,
        )
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.read_token = cls.state.tokens.create("reader", role="read", rate_limit=500, burst=500)["token"]
        cls.write_token = cls.state.tokens.create("writer", role="write", rate_limit=500, burst=500)["token"]
        cls.admin_token = cls.state.tokens.create("admin", role="admin", rate_limit=500, burst=500)["token"]

    @classmethod
    def tearDownClass(cls):
        cls.state._reaper_stop.set()
        cls.state.tunnel.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        gate = self.state.confirm_gate
        with gate._lock:
            gate._pending.clear()
            gate._allowances.clear()
            gate._decisions.clear()
            gate._consumed.clear()

    # -- helpers --------------------------------------------------------------

    def raw(self, path, method="GET", body=None, token=None, extra_headers=None, timeout=15):
        """(status, raw_text, headers) — never raises on an HTTP error status."""
        headers = dict(extra_headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            return -1, f"transport error: {exc}", {}

    #: What a hostile web page looks like to `_is_local_convenience_request()`.
    #: Sending it switches off the loopback read allowance, so whatever comes
    #: back was granted by a credential — never by "you are on localhost".
    CROSS_SITE = {"Sec-Fetch-Site": "cross-site"}

    @staticmethod
    def jsonrpc_envelope(body):
        """Parse an MCP response, whether the server chose JSON or SSE.

        `/mcp` answers `application/json` for a single `tools/call`, but the
        Streamable HTTP transport is allowed to answer the same request as
        `text/event-stream`, and a real client sends an Accept header that
        permits both. Read the verdict either way instead of pinning the wire
        format, so this suite tests the gate and not the framing.
        """
        text = (body or "").lstrip()
        if text.startswith("{"):
            return json.loads(text)
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        return json.loads(payload)
                    except ValueError:
                        continue
        raise AssertionError(f"no JSON-RPC envelope in response: {body[:240]!r}")

    def approve(self, request_id):
        """Answer a pending confirmation the way an operator does."""
        status, body, _ = self.raw(
            "/api/confirmations", method="POST", token=self.admin_token,
            body={"action": "approve", "requestId": request_id, "note": "test-operator"},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["ok"], body)

    # -----------------------------------------------------------------------
    # P0-S1 / P3-T1 — the gate covers both transports, identically
    # -----------------------------------------------------------------------

    #: (job kind, payload) pairs that are destructive or arbitrary-code
    #: execution, and the MCP tool that must reach the same verdict.
    GATED_WORK = [
        ("run_luau", {"code": "print('pwned over REST')"}),
        ("delete", {"paths": ["Workspace.Baseplate"]}),
        ("write_script", {"parent": "ServerStorage", "name": "X", "className": "Script",
                          "source": "return 1"}),
        # `build_tree` takes an *array* of nodes — a bare dict is a -32602 at the
        # MCP door, which would make the two-transport comparison vacuous.
        ("build", {"tree": [{"name": "X", "className": "Folder"}]}),
        ("playtest", {"action": "start_play"}),
        ("virtual_input", {"steps": [{"action": "keydown", "key": "e"}]}),
    ]

    def test_server_bind_never_calls_getfqdn(self):
        """HTTPServer.server_bind reverse-resolves the bind address (getfqdn)
        before listen(); where that lookup stalls, the bound socket stays
        silent for the whole stall and readiness probes time out against a
        healthy bridge. Binding must never call it."""
        with mock.patch("socket.getfqdn", side_effect=AssertionError("getfqdn called during bind")):
            httpd, state = create_http_server(host="127.0.0.1", port=0, token="bind-test-token",
                                              state_dir=tempfile.mkdtemp(prefix="arena-bind-"))
        try:
            self.assertEqual(httpd.server_name, "127.0.0.1")
            self.assertEqual(httpd.server_port, httpd.server_address[1])
            self.assertGreater(httpd.server_port, 0)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}/api/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                httpd.shutdown()
                httpd.server_close()
        finally:
            state._reaper_stop.set()
            state.tunnel.stop()

    def test_rest_enqueue_cannot_bypass_the_confirmation_gate(self):
        """Pre-6.1.0: `POST /api/jobs {"type":"run_luau"}` returned 201 with the
        gate on, because `--require-confirm` only wrapped `tools/call`."""
        for kind, payload in self.GATED_WORK:
            status, body, _ = self.raw("/api/jobs", method="POST", token=self.write_token,
                                       body={"type": kind, "payload": payload})
            self.assertEqual(status, 403, f"{kind} was enqueued over REST: {body[:200]}")
            detail = json.loads(body)
            self.assertTrue(str(detail.get("requestId", "")).startswith("cfm-"),
                            f"{kind}: 403 must carry the pending requestId, got {detail}")
            self.assertIn("confirmation", detail["error"], detail["error"])
            with self.state.lock:
                self.assertEqual(len(self.state.jobs), 0, f"{kind} reached the queue")

    def test_both_transports_reach_the_same_verdict_for_the_same_work(self):
        """One decision, two doors: `/mcp` `tools/call` and `POST /api/jobs` must
        agree for every gated tool, and both must unblock on one approval."""
        from mcp_core import TOOL_MAP, job_tool_name, job_kind_is_read_only

        modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        pairs = 0
        for kind, payload in self.GATED_WORK:
            tool = job_tool_name(kind)
            self.assertIsNotNone(tool, f"{kind} has no tool mapping — it would fail closed silently")
            self.assertIn(tool, TOOL_MAP, f"{tool} is not a registered tool")
            self.assertFalse(job_kind_is_read_only(kind, payload), f"{kind} must count as a write")

            # Door 1: MCP.
            rpc = {"jsonrpc": "2.0", "id": f"mcp-{kind}", "method": "tools/call", "_meta": dict(modern),
                   "params": {"name": tool, "arguments": payload}}
            mcp_status, mcp_body, _ = self.raw("/mcp", method="POST", token=self.write_token,
                                               body=rpc,
                                               extra_headers={"Accept": "application/json, text/event-stream"})
            self.assertEqual(mcp_status, 200, mcp_body[:300])
            envelope = self.jsonrpc_envelope(mcp_body)
            # A JSON-RPC `error` means the payload never reached the gate (bad
            # arguments, unknown tool), which would make this comparison vacuous.
            self.assertIn("result", envelope,
                          f"{kind}: /mcp answered {envelope.get('error') or envelope}")
            result = envelope["result"]
            self.assertEqual(result.get("resultType"), "input_required", f"{tool}: {str(result)[:220]}")
            self.assertEqual(result["structuredContent"]["reason"], "confirmation_required")
            mcp_request = result["structuredContent"]["requestId"]

            # Door 2: REST. Same kind+payload ⇒ an independent request, but the
            # same verdict and the same tool name in the message.
            rest_status, rest_body, _ = self.raw("/api/jobs", method="POST", token=self.write_token,
                                                 body={"type": kind, "payload": payload})
            self.assertEqual(rest_status, 403, rest_body[:300])
            rest_detail = json.loads(rest_body)
            self.assertIn(tool, rest_detail["error"], rest_detail["error"])
            pairs += 1

            # One operator approval unblocks the REST retry...
            self.approve(rest_detail["requestId"])
            status, body, _ = self.raw(
                "/api/jobs", method="POST", token=self.write_token,
                body={"type": kind, "payload": payload,
                      "confirmation": {"requestId": rest_detail["requestId"]}},
            )
            self.assertIn(status, (200, 201), f"{kind} did not enqueue after approval: {body[:220]}")
            with self.state.lock:
                self.state.jobs.clear()
                self.state.pending.clear()
                self.state.history.clear()

            # ...and the MCP call carries its own signed state, which the gate
            # honours without a second operator round-trip.
            retry = dict(rpc)
            retry["id"] = f"mcp-{kind}-retry"
            retry["params"] = dict(rpc["params"], requestState=result["requestState"],
                                   inputResponses={"confirm": {"action": "accept",
                                                               "content": {"decision": "approve"}}})
            self.approve(mcp_request)
            st2, body2, _ = self.raw("/mcp", method="POST", token=self.write_token, body=retry,
                                     extra_headers={"Accept": "application/json, text/event-stream"})
            self.assertEqual(st2, 200, body2[:300])
            res2 = json.loads(body2)["result"]
            self.assertNotEqual(res2.get("resultType"), "input_required", f"{tool} stayed gated: {str(res2)[:220]}")
            with self.state.lock:
                self.state.jobs.clear()
                self.state.pending.clear()
                self.state.history.clear()

        self.assertEqual(pairs, len(self.GATED_WORK))

    def test_arbitrary_code_execution_is_in_the_curated_destructive_set(self):
        """`execute_luau` and `probe` carry `destructiveHint: true` but were not
        members of `CONFIRM_GATED_TOOLS`, so mode `destructive` let them through."""
        from mcp_core import CONFIRM_GATED_TOOLS, TOOL_MAP, job_tool_name
        # P5-M2 added `require_fresh`: destructiveHint true, its own description says "may
        # need confirmation", and it can run a probe - the same class of risk. `write` and
        # `all` modes already gated it; `destructive` keys on this list and let it through.
        for name in ("run_luau", "execute_luau", "probe", "require_fresh"):
            self.assertIn(name, CONFIRM_GATED_TOOLS, name)
        for name in ("execute_luau", "probe", "require_fresh"):
            self.assertTrue(TOOL_MAP[name]["annotations"]["destructiveHint"], name)
        # Negative control in the mode the curated set actually governs. The
        # fixture server runs `--require-confirm=all`, where `requires()` answers
        # True for everything, so asserting "a read is free" against it would be
        # vacuous — build the destructive gate the way `BridgeState.__init__`
        # does and check that one.
        from confirm_gate import ConfirmGate
        destructive = ConfirmGate(mode="destructive", secret="unit-test-secret",
                                  destructive_tools=CONFIRM_GATED_TOOLS)
        for name in ("run_luau", "execute_luau", "probe", "require_fresh"):
            # `run_luau` is a job *kind*; the tool it dispatches to is
            # `execute_luau`, and the gate keys on tool names.
            tool = job_tool_name(name) or name
            self.assertTrue(destructive.requires(tool, TOOL_MAP[tool]["annotations"], {"code": "print(1)"}),
                            f"{name} slips through `--require-confirm=destructive`")
        for name in ("ping_studio", "get_studio_state", "script_read"):
            self.assertFalse(destructive.requires(name, TOOL_MAP[name]["annotations"], {}),
                             f"{name} is a read and must not need a human in `destructive` mode")

    def test_read_only_oracle_stays_the_single_source_of_truth(self):
        """The REST path must ask `is_tool_call_read_only`, not a job-type list,
        so an argument-level read (`action: "get"`) stays free in `write` mode."""
        from mcp_core import is_tool_call_read_only, job_kind_is_read_only, job_tool_name
        cases = [
            ("attributes", {"action": "get", "paths": ["Workspace"]}, True),
            ("attributes", {"action": "set", "paths": ["Workspace"], "attributes": {"a": 1}}, False),
            ("camera", {"action": "get"}, True),
            ("camera", {"action": "set", "fov": 80}, False),
            ("history", {"action": "status"}, True),
            ("history", {"action": "undo"}, False),
            ("playtest", {"action": "status"}, True),
            ("playtest", {"action": "start_play"}, False),
            ("tags", {"action": "list_all"}, True),
            ("tags", {"action": "add", "paths": ["Workspace"], "tag": "T"}, False),
            ("plugin_handoff", {"action": "capabilities"}, True),
            ("plugin_handoff", {"action": "inspect"}, True),
            ("plugin_handoff", {"action": "publish", "paths": ["Workspace.Baseplate"]}, False),
            ("plugin_handoff", {"action": "clear", "handoffId": "h1"}, False),
            ("device_simulator", {"action": "status"}, True),
            ("device_simulator", {"action": "set_device", "device": "iPhone"}, False),
            ("run_luau", {"code": "return 1"}, False),
            ("ping", {}, True),
            ("studio_state", {}, True),
            ("get_tree", {"path": "StarterGui"}, True),
            ("hash_scripts", {"root": "game"}, True),
        ]
        for kind, payload, expected in cases:
            self.assertEqual(job_kind_is_read_only(kind, payload), expected, (kind, payload))
            tool = job_tool_name(kind)
            if tool:
                self.assertEqual(is_tool_call_read_only(tool, payload), expected, (tool, payload))
        # Unmapped kinds fail closed: a brand-new job type is a write until
        # somebody says otherwise.
        self.assertFalse(job_kind_is_read_only("brand_new_kind", {}))
        self.assertIsNone(job_tool_name("brand_new_kind"))

    def test_a_rest_caller_cannot_claim_the_dispatcher_cleared_the_gate(self):
        """`gateCleared` is set only from the in-process call context; a body
        field of the same name must not be able to skip the gate."""
        status, body, _ = self.raw("/api/jobs", method="POST", token=self.write_token,
                                   body={"type": "run_luau", "payload": {"code": "print(1)"},
                                         "gateCleared": True, "principal": "owner"})
        self.assertEqual(status, 403, body[:220])
        self.assertIn("requestId", json.loads(body))
        with self.state.lock:
            self.assertEqual(len(self.state.jobs), 0)

    def test_a_client_cannot_answer_its_own_confirmation(self):
        """A human in the loop means a human, not the caller.

        `elicitation_capable` is derived from per-request `_meta`
        (`io.modelcontextprotocol/clientCapabilities`) — a field the *caller*
        writes. Accepting `inputResponses` from a caller that declared the
        capability let a prompt-injected agent approve its own `execute_luau`
        with two extra JSON fields, which made the whole gate decoration.
        """
        from mcp_core import META_CLIENT_CAPABILITIES
        modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                  META_CLIENT_CAPABILITIES: {"elicitation": {}}}
        code = "print('self-approved')"

        def call(msg_id, **extra_params):
            rpc = {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "_meta": dict(modern),
                   "params": dict({"name": "execute_luau", "arguments": {"code": code}}, **extra_params)}
            status, body, _ = self.raw("/mcp", method="POST", token=self.write_token, body=rpc)
            self.assertEqual(status, 200, body[:240])
            envelope = self.jsonrpc_envelope(body)
            self.assertIn("result", envelope, envelope.get("error"))
            return envelope["result"]

        first = call("self-1")
        self.assertEqual(first["resultType"], "input_required", str(first)[:240])
        state_token = first.get("requestState")
        self.assertTrue(state_token, "a modern client is handed a requestState to echo")
        request_id = first["structuredContent"]["requestId"]

        # The bypass attempt: echo the state, declare elicitation, answer yes.
        second = call("self-2", requestState=state_token,
                      inputResponses={"confirm": {"decision": "approve"}})
        self.assertEqual(second["resultType"], "input_required",
                         f"the client approved its own call: {str(second)[:240]}")
        self.assertEqual(second["structuredContent"]["reason"], "client_answers_disabled")
        self.assertEqual(second["structuredContent"]["requestId"], request_id,
                         "the original request must stay pending, not be re-minted")
        self.assertIn("operator", json.dumps(second).lower())
        with self.state.lock:
            self.assertEqual(len(self.state.jobs), 0, "self-approved work reached the queue")

        # The same request unblocks the moment a human answers it out-of-band.
        self.approve(request_id)
        status, body, _ = self.raw("/api/jobs", method="POST", token=self.write_token,
                                   body={"type": "run_luau", "payload": {"code": code},
                                         "confirmation": {"requestId": request_id}})
        self.assertEqual(status, 201, body[:240])

        # And the opt-in is real: an operator who runs a host that genuinely
        # elicits keeps the in-band flow by setting the documented variable.
        with self.state.lock:
            self.state.jobs.clear()
            self.state.history.clear()
        with mock.patch.object(self.state.confirm_gate, "trust_client_answers", True):
            trusted_first = call("self-3")
            self.assertEqual(trusted_first["resultType"], "input_required")
            trusted_second = call("self-4", requestState=trusted_first["requestState"],
                                  inputResponses={"confirm": {"decision": "approve"}})
            self.assertNotEqual(trusted_second.get("resultType"), "input_required",
                                f"the opt-in did not restore the in-band flow: {str(trusted_second)[:240]}")
            self.assertNotIn("confirmation_required", json.dumps(trusted_second))

    # -----------------------------------------------------------------------
    # P0-S2 / P3-T2 — no credential disclosure to a limited caller
    # -----------------------------------------------------------------------

    #: Every route the bridge serves, with a method and a body that reaches the
    #: handler. Table-driven so a route added later is covered by construction —
    #: `test_route_table_matches_the_server_source` fails if one is missing.
    ROUTES = [
        ("/", "GET", None),
        ("/api/agent-guide", "GET", None),
        ("/api/audit", "GET", None),
        ("/api/audit?verify=1", "GET", None),
        ("/api/bus", "GET", None),
        ("/api/workflow", "GET", None),
        ("/api/designer", "GET", None),
        ("/api/designer/", "GET", None),
        ("/api/developer/time", "GET", None),
        ("/api/chat", "GET", None),
        # v7.0.6: the local console's one-shot credential handoff. It must be in
        # this table so the sweep proves it never discloses the owner token to an
        # anonymous/limited caller (it mints a ticket, not a credential).
        ("/api/local-bootstrap", "POST", {}),
        ("/api/chat-servers", "GET", None),
        ("/chat", "GET", None),
        ("/api/confirmations", "GET", None),
        ("/api/events?once=1", "GET", None),
        ("/api/health", "GET", None),
        ("/api/jobs", "GET", None),
        ("/api/kit/assets", "GET", None),
        ("/api/kit/catalog?category=modules", "GET", None),
        ("/api/kit/catalog?category=modules&item=NetworkGuard", "GET", None),
        ("/api/kit/cloud-icons?query=shield&limit=3", "GET", None),
        # Smallest render the handler accepts: the sweep visits every route as
        # anonymous, read and write, and this one draws a PNG each time.
        ("/api/kit/viewport-preview?width=240&height=160", "GET", None),
        ("/api/local-boot", "GET", None),
        ("/api/metrics", "GET", None),
        ("/api/ops", "GET", None),
        ("/api/peers", "GET", None),
        ("/api/policy", "GET", None),
        ("/api/plugin-status", "GET", None),
        ("/api/plugin/download", "GET", None),
        # The plugin's long-poll. `wait=0` keeps the sweep from blocking and
        # `goodbye=1` makes the write-scoped visit unregister its probe peer
        # instead of leaving a fake Studio behind for the next test.
        ("/api/poll?peer=route-sweep&dm=edit&place=Sweep&placeId=1&pv=6.1.0&wait=0&goodbye=1",
         "GET", None),
        ("/api/self-test?includeStudioSmoke=false", "GET", None),
        # v8.6.0: async self-test tasks + opt-in session recorder. The bare
        # "/api/tasks/" entry covers the prefix literal the route-table guard
        # derives from `path.startswith("/api/tasks/")`; timeout=10 keeps the
        # sweep's write-token start from leaving a long-running suite child.
        ("/api/tasks", "GET", None),
        ("/api/tasks/", "GET", None),
        ("/api/tasks/selftest-probe", "GET", None),
        ("/api/tasks/selftest-probe/cancel", "POST", {}),
        ("/api/self-test/start?timeout=10&smoke=0", "POST", {}),
        ("/api/recording", "GET", None),
        ("/api/recording", "POST", {"action": "stop"}),
        ("/api/snapshots", "GET", None),
        ("/api/sse-ticket", "GET", None),
        ("/api/state", "GET", None),
        ("/api/studios", "GET", None),
        ("/api/subscriptions", "GET", None),
        ("/api/tunnel", "GET", None),
        ("/.well-known/mcp/server-card.json", "GET", None),
        ("/static/dashboard.js", "GET", None),
        ("/static/designer.js", "GET", None),
        ("/static/designer.css", "GET", None),
        ("/static/index.html", "GET", None),
        ("/api/designer", "POST", {"action": "list"}),
        ("/api/developer/time", "POST", {"action": "status"}),
        ("/api/bus", "POST", {"action": "status"}),
        ("/api/chat", "POST", {"action": "poll"}),
        ("/api/chat-servers", "POST", {"action": "chat_snapshot"}),
        # A DM and a channel post on the write visit: this sweeps the chat
        # service for a credential leak, so the write path is the interesting one.
        ("/api/chat-servers", "POST", {"action": "dm_post", "text": "route sweep", "role": "operator"}),
        ("/api/confirmations", "POST", {"action": "status"}),
        ("/api/jobs", "POST", {"type": "ping"}),
        ("/api/mcp/events", "POST", {"kind": "route_sweep", "detail": {"probe": True}}),
        ("/api/playtest/force-stop", "POST", {"action": "evict_only", "reason": "route_sweep"}),
        ("/api/queue/clear", "POST", {}),
        ("/api/result", "POST", {"id": "route-sweep-nope", "ok": False, "error": "probe"}),
        ("/api/snapshots", "POST", {"action": "list"}),
        ("/api/studios", "POST", {"action": "list"}),
        ("/api/subscriptions/close", "POST", {"id": "sub-none"}),
        ("/api/tokens", "POST", {"action": "list"}),
        ("/api/tunnel", "POST", {"action": "status"}),
        # v8.5.0: outbound webhooks. The list route never returns secrets
        # (secretSet only); the sweep proves that for every caller class.
        ("/api/webhooks", "GET", None),
        ("/api/webhooks", "POST", {"action": "test"}),
        ("/api/ui/export-web", "POST", {"tree": {"name": "Workspace"}}),
        ("/api/ui/import-web", "POST", {"preset": "rpg_hud", "installInStudio": False}),
        ("/mcp", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    ]

    def test_route_table_matches_the_server_source(self):
        """Guard for the sweep below: every `/api/*` and `/static/*` route the
        server dispatches must appear in `ROUTES`, so a new route cannot escape
        the disclosure check by being unlisted."""
        src = (HERE / "server.py").read_text(encoding="utf-8")
        literal = set(re.findall(r'if path == "(/[A-Za-z0-9._/\-]+)"', src))
        literal |= set(re.findall(r'if path\.startswith\("(/[A-Za-z0-9._/\-]+)"\)', src))
        # Prefix routes are covered by one representative member each.
        prefix_roots = {"/api/jobs/", "/api/snapshots/", "/api/kit/image/", "/api/kit/audio/",
                        "/api/kit/model/", "/api/kit/thumbnail/", "/api/kit/procedural/",
                        "/api/kit/synth-audio/", "/static/"}
        covered = set()
        for path, _method, _body in self.ROUTES:
            clean = path.split("?", 1)[0]
            covered.add(clean)
            for root in prefix_roots:
                if clean.startswith(root):
                    covered.add(root)
        missing = sorted(p for p in literal
                         if p not in covered
                         and not any(p.startswith(root) for root in prefix_roots)
                         and p not in prefix_roots)
        self.assertEqual(missing, [], f"add these routes to TestV61SecurityHardening.ROUTES: {missing}")

    def test_no_limited_caller_ever_sees_the_owner_credential(self):
        """Sweep every route as (a) nobody, (b) read, (c) write. The owner token
        must not appear in a body or a header for any of them. Pre-6.1.0,
        `/api/plugin/download` and `/api/local-boot` both leaked it."""
        offenders = []
        for path, method, body in self.ROUTES:
            for label, token in (("anonymous", None), ("read", self.read_token),
                                 ("write", self.write_token)):
                status, text, headers = self.raw(path, method=method, body=body, token=token)
                if status == -1:
                    continue  # refused at the transport level: nothing leaked
                haystacks = [text] + [f"{k}: {v}" for k, v in headers.items()]
                for hay in haystacks:
                    if self.OWNER in hay:
                        offenders.append((label, method, path, hay[:160]))
        self.assertEqual(offenders, [], f"owner credential disclosed: {offenders}")

    def test_plugin_download_is_admin_only_and_bakes_a_dedicated_token(self):
        """Pre-6.1.0: read-scoped, and it baked `state.token` into the Lua."""
        for label, token, want in (("anonymous", None, 401), ("read", self.read_token, 403),
                                   ("write", self.write_token, 403), ("admin", self.admin_token, 200)):
            status, body, headers = self.raw("/api/plugin/download", token=token)
            self.assertEqual(status, want, f"{label}: {body[:160]}")
            if want != 200:
                self.assertNotIn(self.OWNER, body)
                continue
            self.assertIn("ArenaBridge.lua", headers.get("Content-Disposition", ""))
            baked = re.search(r'local BRIDGE_TOKEN = "([^"]*)"', body)
            self.assertIsNotNone(baked, "the download must still carry a usable credential")
            self.assertNotEqual(baked.group(1), self.OWNER, "the owner token was baked into the plugin")
            self.assertTrue(baked.group(1).startswith("arb_"), baked.group(1)[:12])
            # It is a real, separately revocable write token.
            rows = [r for r in self.state.tokens.list()["tokens"]
                    if r["label"].startswith("plugin-download:")]
            self.assertTrue(rows, "the mint must be recorded")
            self.assertEqual(rows[-1]["role"], "write")
            self.assertIsNotNone(rows[-1]["expires"], "the minted token must expire")
            st, _, _ = self.raw("/api/poll?peer=mint-probe&dm=edit&place=P&placeId=1&pv=6.1.0&wait=0",
                                token=baked.group(1))
            self.assertEqual(st, 200, "the baked token must actually authenticate")
            audit = json.dumps(self.state.telemetry.audit.tail(40))
            self.assertIn("plugin-download", audit, "the mint must be auditable")

    def test_local_boot_withholds_the_credential_from_a_limited_caller(self):
        """Pre-6.1.0: any loopback request got `"token": "<owner>"`."""
        for label, token in (("anonymous", None), ("read", self.read_token), ("write", self.write_token)):
            status, body, _ = self.raw("/api/local-boot", token=token)
            self.assertEqual(status, 200, f"{label}: the boot payload itself is not secret")
            data = json.loads(body)
            self.assertEqual(data["token"], "", f"{label} was handed a credential")
            self.assertTrue(data["tokenRequired"])
            self.assertTrue(data["tokenWithheld"], f"{label} should be told why")
            self.assertEqual(len(data["tools"]), len(TOOL_SPECS), "the tool list must still render")
        status, body, _ = self.raw("/api/local-boot", token=self.admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["token"], self.OWNER,
                         "an admin caller may still self-fill the dashboard")

    def test_query_string_credentials_are_refused_outside_the_plugin_routes(self):
        """`?token=` leaked into proxy logs, browser history and Referer. It is
        now accepted only where a header is impossible (the plugin's poll/result
        and the ticketed SSE stream).

        The loopback read allowance is switched off first, or a 200 proves
        nothing about the query token: `_is_local_convenience_request()` hands an
        anonymous localhost caller `read` on discovery routes. `Sec-Fetch-Site:
        cross-site` is precisely how that helper recognises a hostile web page
        talking to localhost, so with it sent, any 200 below can only have come
        from the credential in the URL.
        """
        for path in ("/api/state", "/api/ops", "/api/jobs", "/api/tokens"):
            status, body, _ = self.raw(f"{path}?token={urllib.parse.quote(self.OWNER)}",
                                       extra_headers=self.CROSS_SITE)
            self.assertIn(status, (401, 403), f"{path} still accepts ?token=: {status} {body[:140]}")
            self.assertNotIn(self.OWNER, body)
            # The same credential in a header still works from the same origin,
            # so the rejection above is about *where* the secret travelled and
            # not about the secret being wrong.
            ok_status, ok_body, _ = self.raw(path, token=self.OWNER, extra_headers=self.CROSS_SITE)
            self.assertEqual(ok_status, 200, f"{path} must accept a header credential: {ok_body[:160]}")

        # `/api/local-boot` answers 200 for everybody by design — the dashboard
        # has to render before it has a token — so the assertion is that the
        # credential in the URL buys nothing.
        status, body, _ = self.raw(f"/api/local-boot?token={urllib.parse.quote(self.OWNER)}",
                                   extra_headers=self.CROSS_SITE)
        self.assertEqual(status, 200, body[:160])
        boot = json.loads(body)
        self.assertEqual(boot["token"], "", "a URL credential must not unlock the owner token")
        self.assertFalse(boot["authenticated"], "the query token was accepted")
        self.assertTrue(boot["tokenWithheld"])

        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        status, body, _ = self.raw(f"/mcp?token={urllib.parse.quote(self.OWNER)}", method="POST", body=rpc,
                                   extra_headers={"Accept": "application/json, text/event-stream",
                                                  **self.CROSS_SITE})
        self.assertEqual(status, 401, f"/mcp still accepts ?token=: {body[:160]}")
        # The plugin routes keep working with a query token (RequestAsync cannot
        # be relied on to send headers across Studio versions).
        for path in ("/api/poll?peer=qt-probe&dm=edit&place=P&placeId=1&pv=6.1.0&wait=0",
                     "/api/result"):
            status, body, _ = self.raw(f"{path}&token={urllib.parse.quote(self.write_token)}"
                                       if "?" in path else f"{path}?token={urllib.parse.quote(self.write_token)}",
                                       method="POST" if path == "/api/result" else "GET",
                                       body={"id": "nope", "ok": False, "error": "probe"}
                                       if path == "/api/result" else None)
            self.assertNotIn(status, (401, 403), f"{path} must keep accepting the plugin's query token: {body[:160]}")

    def test_sse_ticket_is_single_use_and_cannot_reach_another_route(self):
        """The dashboard's `EventSource` cannot set a header, so it redeems a
        one-shot ticket instead of putting the owner token in the URL."""
        status, body, _ = self.raw("/api/sse-ticket", token=self.read_token)
        self.assertEqual(status, 200, body[:200])
        ticket = json.loads(body)["ticket"]
        self.assertGreaterEqual(len(ticket), 24, "the ticket must be unguessable")
        st1, _, _ = self.raw(f"/api/events?once=1&ticket={urllib.parse.quote(ticket)}")
        self.assertEqual(st1, 200, "the ticket must authenticate the stream once")
        st2, _, _ = self.raw(f"/api/events?once=1&ticket={urllib.parse.quote(ticket)}")
        self.assertEqual(st2, 401, "the ticket must be single-use")
        for path in ("/api/state", "/api/ops", "/api/tokens", "/api/plugin/download"):
            st, _, _ = self.raw(f"{path}?ticket={urllib.parse.quote(ticket)}")
            self.assertIn(st, (401, 403), f"{path} accepted an SSE ticket")
        # Minting a ticket needs a credential in the first place.
        st, _, _ = self.raw("/api/sse-ticket")
        self.assertIn(st, (401, 403), "an anonymous caller must not be able to mint a ticket")
        self.assertFalse(self.state.consume_sse_ticket(""), "an empty ticket must not validate")
        self.assertFalse(self.state.consume_sse_ticket("not-a-ticket"))

    # -----------------------------------------------------------------------
    # P0-S3 — dashboard XSS and clickjacking
    # -----------------------------------------------------------------------

    def test_dashboard_and_static_assets_send_a_strict_csp(self):
        for path, ctype in (("/", "text/html"), ("/static/index.html", "text/html"),
                            ("/static/dashboard.js", "application/javascript"),
                            ("/static/dashboard.css", "text/css")):
            status, _body, headers = self.raw(path)
            self.assertEqual(status, 200, path)
            csp = headers.get("Content-Security-Policy", "")
            self.assertTrue(csp, f"{path} sent no Content-Security-Policy")
            self.assertIn("default-src 'self'", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertNotIn("unsafe-inline", csp.split("script-src")[1].split(";")[0],
                             f"{path}: script-src must not allow inline script")
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertEqual(headers.get("X-Frame-Options"), "DENY", path)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", path)
            self.assertEqual(headers.get("Referrer-Policy"), "no-referrer", path)
            self.assertEqual(ctype, headers.get("Content-Type", "").split(";")[0].strip(), path)
        for path in ("/static/arena-dashboard-hero.png", "/static/studio-plugin-mark.png"):
            status, _body, headers = self.raw(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers.get("Content-Type", "").split(";")[0].strip(), "image/png")
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", path)

    def test_dashboard_controls_have_clear_accessible_states(self):
        css = (HERE / "static" / "dashboard.css").read_text(encoding="utf-8")
        for selector in (
            "button.primary:hover:not(:disabled)", "button.danger", "button:disabled",
            "button:focus-visible", "nav .tab-btn.active", 'input[type="checkbox"]',
            "@media(max-width:430px)", ".facility-room.is-selected", ".wf-toolbar",
        ):
            self.assertIn(selector, css, f"dashboard control style is missing: {selector}")

    def test_served_page_has_no_inline_script_or_handler(self):
        """The CSP above is only honest if the page obeys it. Pre-6.1.0 the page
        carried ~133 `onclick="fn('${esc(x)}')"` sites and one inline <script>."""
        status, html, _ = self.raw("/")
        self.assertEqual(status, 200)
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)", "an inline <script> would be CSP-blocked")
        self.assertNotRegex(html, r"\son[a-z]+\s*=", "an inline handler would be CSP-blocked")
        self.assertIn('<link rel="stylesheet" href="/static/dashboard.css?v=', html)
        self.assertIn('<script src="/static/dashboard.js?v=', html)
        self.assertIn("/static/studio-plugin-mark.png?v=", html)
        self.assertIn("Build in Studio.", html)
        self.assertNotIn("__BRIDGE_ASSET_HASH__", html)
        self.assertIn(f"v{bridge_server.VERSION}", html)
        self.assertNotIn("__BRIDGE_VERSION__", html)
        self.assertGreater(html.count("data-act="), 100, "the delegated surface should be intact")

    def test_static_route_serves_only_whitelisted_assets(self):
        for path in ("/static/dashboard.js", "/static/dashboard.css", "/static/index.html",
                     "/static/arena-dashboard-hero.png", "/static/studio-plugin-mark.png"):
            status, body, headers = self.raw(path)
            self.assertEqual(status, 200, path)
            self.assertGreater(len(body), 1000, path)
            self.assertNotIn("__BRIDGE_VERSION__", body, f"{path} must be version-stamped")
            self.assertIn("max-age", headers.get("Cache-Control", ""))
        for name in ("arena-dashboard-hero.png", "studio-plugin-mark.png"):
            image, content_type = bridge_server.static_asset(name)
            self.assertEqual(content_type, "image/png")
            self.assertTrue(image.startswith(bytes.fromhex("89504e470d0a1a0a")), name)
        css = bridge_server.static_asset("dashboard.css")[0]
        hero_hash = bridge_server._asset_fingerprint("arena-dashboard-hero.png")
        self.assertIn(f"/static/arena-dashboard-hero.png?v={hero_hash}", css)
        for path in ("/static/../../server.py", "/static/..%2fserver.py", "/static/bridge.token",
                     "/static/nope.js", "/static/", "/static/index.html/../../mcp_core.py"):
            status, body, _ = self.raw(path)
            self.assertEqual(status, 404, f"{path} returned {status}")
            self.assertNotIn("def make_http_handler", body, f"{path} served Python source")
            self.assertNotIn(self.OWNER, body)

    def test_dashboard_harness_proves_escaping_and_delegation(self):
        """`tools/dashboard_harness.js` loads the real dashboard module in a stub
        DOM and asserts `esc()`/`studioCard()`/`actData()` behaviour. Run with a
        negative control so a green harness cannot be vacuous."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed; the harness cannot run")
        good = subprocess.run([node, str(HERE / "tools" / "dashboard_harness.js"), "--json"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(good.returncode, 0, good.stdout[-3000:] + good.stderr[-1500:])
        report = json.loads(good.stdout)
        self.assertTrue(report["ok"])
        names = {row["name"] for row in report["checks"]}
        for needle in ("esc escapes the full attribute-breaking set",
                       "studioCard renders hostile peer/place data as inert markup",
                       "static/index.html has no inline handlers and no inline script",
                       "every data-act resolves and every data-args parses"):
            self.assertIn(needle, names)

        # Negative control: restore the pre-6.1.0 `esc` and inline pin button in a
        # throwaway copy and confirm the harness fails on it.
        js = (HERE / "static" / "dashboard.js").read_text(encoding="utf-8")
        # Swap the escaper's character class rather than a whole line, so the
        # control keeps applying if the line is ever reformatted.
        hardened_class = '/[&<>"\'`]/g'
        self.assertIn(hardened_class, js,
                      "the hardened esc() character class changed; update this negative control")
        vulnerable = js.replace(hardened_class, "/[&<>]/g", 1)
        vulnerable = vulnerable.replace(
            "c => ESC_MAP[c]", "c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])", 1)
        delegated_pin = "${actData('pinStudio', s.peerId)}"
        self.assertIn(delegated_pin, vulnerable,
                      "the pin button is no longer delegated; update this negative control")
        vulnerable = vulnerable.replace(
            delegated_pin, "onclick='pinStudio(${esc(JSON.stringify(s.peerId))})'", 1)
        self.assertNotEqual(vulnerable, js, "the negative control did not apply; the harness is untested")
        with tempfile.TemporaryDirectory(prefix="arena-v61-negctl-") as neg:
            neg = Path(neg)
            (neg / "static").mkdir()
            (neg / "tools").mkdir()
            (neg / "static" / "dashboard.js").write_text(vulnerable, encoding="utf-8")
            shutil.copy(HERE / "static" / "index.html", neg / "static" / "index.html")
            shutil.copy(HERE / "static" / "dashboard.css", neg / "static" / "dashboard.css")
            shutil.copy(HERE / "static" / "designer.css", neg / "static" / "designer.css")
            shutil.copy(HERE / "static" / "designer.js", neg / "static" / "designer.js")
            # v6.5: the canvas and facility scripts are loaded into the harness VM
            # alongside dashboard.js, so the negative control carries them too.
            shutil.copy(HERE / "static" / "workflow_canvas.js", neg / "static" / "workflow_canvas.js")
            shutil.copy(HERE / "static" / "facility.js", neg / "static" / "facility.js")
            shutil.copy(HERE / "tools" / "dashboard_harness.js", neg / "tools" / "dashboard_harness.js")
            bad = subprocess.run([node, str(neg / "tools" / "dashboard_harness.js"), "--json"],
                                 capture_output=True, text=True, timeout=120, cwd=str(neg))
            self.assertEqual(bad.returncode, 1, "the harness passed on vulnerable code — it proves nothing")
            neg_report = json.loads(bad.stdout)
            failed = {row["name"] for row in neg_report["checks"] if row["status"] == "fail"}
            self.assertIn("esc escapes the full attribute-breaking set", failed)
            self.assertIn("studioCard renders hostile peer/place data as inert markup", failed)

    # -----------------------------------------------------------------------
    # P0-S4 / P3-T3 — path traversal, arbitrary writes, SSRF
    # -----------------------------------------------------------------------

    def test_repo_asset_and_save_paths_cannot_leave_their_root(self):
        """Pre-6.1.0: `repoAsset: "../registry.json"` read 3.7 MB from outside
        `assets/images/`, and `saveFile: "~/.arena_write_probe.png"` wrote to $HOME."""
        from mcp_core import UnsafePathError, safe_import_path, safe_local_path
        with tempfile.TemporaryDirectory(prefix="arena-v61-paths-") as tmp:
            root = Path(tmp) / "images"
            (root / "ui").mkdir(parents=True)
            (root / "ui" / "ok.png").write_bytes(b"png")
            (Path(tmp) / "registry.json").write_text('{"secret": true}', encoding="utf-8")
            outside = Path(tmp) / "escape.png"

            self.assertEqual(safe_local_path(root, "ui/ok.png"), (root / "ui" / "ok.png").resolve())
            self.assertEqual(safe_local_path(root, "ui"), (root / "ui").resolve())
            for bad in ("../registry.json", "../../etc/passwd", "/etc/passwd", "~/.arena_probe.png",
                        "C:\\Windows\\win.ini", "\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\x",
                        "ui/../../registry.json", "", "   ", "ui\\x\x00.png"):
                with self.assertRaises(UnsafePathError, msg=f"{bad!r} was accepted"):
                    safe_local_path(root, bad)
            with self.assertRaises(UnsafePathError):
                safe_local_path(root, "ui/missing.png", must_exist=True, allow_dir=False)
            # A symlink inside the root that points outside it must be refused.
            try:
                (root / "link.json").symlink_to(Path(tmp) / "registry.json")
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(UnsafePathError, msg="a symlink escaped the root"):
                    safe_local_path(root, "link.json", must_exist=True, allow_dir=False)
            self.assertFalse(outside.exists())

            # Write-side: `saveFile`/`outputFile` are confined to import roots.
            home_probe = Path.home() / ".arena_write_probe_v61.png"
            for bad in (str(home_probe), "/etc/arena_probe.png", "~/.arena_probe.png",
                        "/proc/self/environ"):
                with self.assertRaises(UnsafePathError, msg=f"{bad!r} was accepted for writing"):
                    safe_import_path(bad, must_exist=False, suffixes=(".png",))
            self.assertFalse(home_probe.exists(), "import_image wrote outside the repo")
            allowed = Path(tmp) / "render.png"
            with mock.patch("mcp_core.import_roots", return_value=(Path(tmp).resolve(),)):
                self.assertEqual(safe_import_path(str(allowed), must_exist=False,
                                                  suffixes=(".png",)), allowed.resolve())
                with self.assertRaises(UnsafePathError):
                    safe_import_path(str(Path(tmp) / "x.exe"), must_exist=False, suffixes=(".png",))
                with self.assertRaises(UnsafePathError):
                    safe_import_path("/etc/passwd", must_exist=False, suffixes=(".png",))

    def test_import_image_refuses_traversal_and_file_urls_end_to_end(self):
        """The §11 repro, driven through the tool itself rather than the helper."""
        from mcp_core import import_image_helper
        client = mock.Mock()
        client.health.return_value = {"studio_connected": False}
        client.submit_job.return_value = {"ok": True, "result": {}}
        with tempfile.TemporaryDirectory(prefix="arena-v61-kit-") as tmp:
            kit = Path(tmp)
            (kit / "assets" / "images").mkdir(parents=True)
            (kit / "registry.json").write_text('{"rows": []}', encoding="utf-8")
            home_probe = Path.home() / ".arena_write_probe_v61b.png"
            with mock.patch("image_pipeline.find_kit_root", return_value=kit), \
                    mock.patch("mcp_core.find_kit_root", return_value=kit, create=True):
                for args in ({"repoAsset": "../registry.json"},
                             {"repoAsset": "../../etc/passwd"},
                             {"imageUrl": "file:///etc/hostname"},
                             {"imageUrl": "http://127.0.0.1:8077/api/state"},
                             {"imageUrl": "http://169.254.169.254/latest/meta-data/"},
                             {"imageUrl": "data:text/plain,hello"},
                             {"imageUrl": "ftp://example.com/x.png"},
                             {"filePath": "/etc/passwd"}):
                    with self.assertRaises(ValueError, msg=f"import_image accepted {args}"):
                        import_image_helper(client, dict(args, saveToRepo=False, name="probe"))
                self.assertFalse(home_probe.exists(), "import_image wrote to $HOME")
                self.assertFalse((kit.parent / "arena_probe.png").exists())

                # The write side is contained rather than refused: `saveSubdir`'s
                # character filter drops `.`, so a traversal attempt degenerates
                # to the default subfolder, and `safe_local_path` is the second
                # line of defence. Either way the bytes must land inside
                # assets/images/ and nowhere else.
                images_dir = (kit / "assets" / "images").resolve()
                for subdir in ("../../..", "../../../../etc", "..\\..\\windows", "ui/../../.."):
                    out = import_image_helper(client, {"base64Data": "aGVsbG8=", "saveToRepo": True,
                                                       "saveSubdir": subdir, "name": "probe"})
                    saved = Path(out["savedToRepo"])
                    self.assertIn(images_dir, saved.parents,
                                  f"saveSubdir={subdir!r} wrote to {saved}")
                    for manifest in (out.get("manifestUpdated") or "",):
                        if manifest:
                            self.assertIn(kit.resolve(), Path(manifest).parents, manifest)
                escaped = [p for p in kit.parent.glob("*") if p.name.startswith("probe")]
                self.assertEqual(escaped, [], f"import_image wrote outside the kit: {escaped}")
                self.assertFalse(home_probe.exists())
                # An argument the schema does not define must stay inert: there is
                # no `saveFile`/`outputFile` sink for an agent to discover by
                # guessing, and inventing one does not move the write elsewhere.
                import_image_helper(client, {"proceduralPreset": "icon_coin", "name": "probe",
                                             "saveToRepo": False, "saveFile": str(home_probe),
                                             "outputFile": str(home_probe)})
                self.assertFalse(home_probe.exists(), "an unknown argument became a write target")

    def test_every_operator_supplied_file_argument_is_confined(self):
        """P0-S4 is only real if it covers *every* file-shaped argument.

        These six were the ones the first pass missed, and each is a different
        kind of primitive: write anywhere (`agent_bus` export, `drift_and_sync`
        pull), read anywhere (`luau_check`, `audit_network_security`,
        `import_images_batch`), and read-then-exfiltrate (`open_cloud_action`
        publish_place uploads whatever file it is handed).
        """
        home = Path.home()
        client = mock.Mock()
        client.health.return_value = {"studio_connected": False}
        client.submit_job.return_value = {"ok": True, "result": {}}
        write_probe = home / ".arena_write_probe_v61d.md"
        read_probes = ("/etc/passwd", "/etc/hostname", str(home / ".bashrc"))

        calls = [
            ("agent_bus export", lambda p: AgentBus().handle({"action": "export", "path": p})),
            ("luau_check", lambda p: run_luau_check(path=p)),
            ("open_cloud_action", lambda p: execute_tool(
                client, "open_cloud_action",
                {"action": "publish_place", "universeId": 1, "placeId": 1, "apiKey": "k", "placeFile": p})),
            ("import_images_batch", lambda p: execute_tool(
                client, "import_images_batch", {"files": [p]})),
            ("import_images_batch dir", lambda p: execute_tool(
                client, "import_images_batch", {"directory": p})),
            ("audit_network_security", lambda p: execute_tool(
                client, "audit_network_security", {"localDir": p, "includeStudio": False})),
            ("drift_and_sync", lambda p: execute_tool(
                client, "drift_and_sync",
                {"mode": "pull", "localDir": p, "studioRoot": "ServerScriptService.GameSystems"})),
        ]
        for label, call in calls:
            for probe in read_probes + (str(write_probe), str(home)):
                with self.assertRaises(ValueError, msg=f"{label} accepted {probe}"):
                    call(probe)
        self.assertFalse(write_probe.exists(), "agent_bus export wrote outside the import roots")

        # And the legitimate use still works: an export into a temp dir, which is
        # an import root, must land on disk exactly as before.
        with tempfile.TemporaryDirectory(prefix="arena-v61-export-") as tmp:
            target = Path(tmp) / "handoff.md"
            out = AgentBus().handle({"action": "export", "path": str(target)})
            self.assertEqual(Path(out["path"]), target)
            self.assertTrue(target.is_file())
            self.assertIn("Agent handoff brief", target.read_text(encoding="utf-8"))

    def test_safe_url_blocks_every_non_http_scheme_and_local_target(self):
        from mcp_core import UnsafeURLError, safe_url
        for bad in ("file:///etc/hostname", "file://localhost/etc/passwd", "data:text/plain,x",
                    "ftp://example.com/a.png", "gopher://127.0.0.1:6379/_INFO",
                    "http://127.0.0.1:8077/api/state", "http://localhost:8077/",
                    "http://[::1]:8077/", "http://169.254.169.254/latest/meta-data/",
                    "http://10.0.0.5/internal", "http://192.168.1.1/", "http://metadata.google.internal/",
                    "http://foo.localhost/", "https://", "//example.com/x", "", "   ",
                    "C:\\Windows\\win.ini", "\\\\server\\share\\x.png",
                    "http://example.com/\x00", "http://example.com/a\nb"):
            with self.assertRaises(UnsafeURLError, msg=f"{bad!r} was accepted"):
                safe_url(bad)
        for good in ("https://example.com/a.png", "http://cdn.example.com/x/y.jpg?q=1",
                     "https://tr.rbxcdn.com/abc.png"):
            self.assertEqual(safe_url(good), good)
        # Internal callers that legitimately talk to the bridge opt out explicitly.
        self.assertEqual(safe_url("http://127.0.0.1:8077/api/state", block_private=False),
                         "http://127.0.0.1:8077/api/state")

    # -----------------------------------------------------------------------
    # P0-S5 — safe defaults
    # -----------------------------------------------------------------------

    def test_default_bind_is_loopback_and_public_binds_warn(self):
        import inspect
        from server import _bind_is_public, create_http_server
        signature = inspect.signature(create_http_server)
        self.assertEqual(signature.parameters["host"].default, "127.0.0.1",
                         "create_http_server must default to loopback")
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn('ap.add_argument("--host", default=os.environ.get("BRIDGE_HOST", "127.0.0.1")', src)
        for host in ("0.0.0.0", "::", "*", "", "10.0.0.5", "bridge.example.com"):
            self.assertTrue(_bind_is_public(host), host)
        for host in ("127.0.0.1", "::1", "localhost"):
            self.assertFalse(_bind_is_public(host), host)
        # A live server really is bound where we asked, and refuses a wider bind
        # only by explicit request.
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")
        with mock.patch("server.print") as shout:
            srv2, st2 = create_http_server(host="0.0.0.0", port=0, token="x" * 24,
                                           state_dir=tempfile.mkdtemp(prefix="arena-v61-bind-"))
            try:
                warnings = " ".join(str(c.args[0]) for c in shout.call_args_list)
                self.assertIn("WARNING: exposed on all interfaces", warnings)
            finally:
                st2._reaper_stop.set()
                st2.tunnel.stop()
                srv2.server_close()

    def test_placeholder_token_is_refused_everywhere(self):
        """Pre-6.1.0: `arena-demo-7f3a` shipped in four files and authenticated."""
        import auth_core
        from auth_core import PLACEHOLDER_TOKEN, TokenStore
        from server import load_token_default
        self.assertEqual(PLACEHOLDER_TOKEN, "arena-demo-7f3a")
        store = TokenStore(Path(self.tmp) / "placeholder-tokens.json", primary_token=PLACEHOLDER_TOKEN)
        self.assertEqual(store.authenticate(PLACEHOLDER_TOKEN), (None, None),
                         "the demo literal must never authenticate")
        self.assertEqual(store.authenticate(f" {PLACEHOLDER_TOKEN} "), (None, None))
        self.assertIsNone(store.authenticate(PLACEHOLDER_TOKEN)[0])
        for value in (PLACEHOLDER_TOKEN, f"BRIDGE_TOKEN={PLACEHOLDER_TOKEN}"):
            with self.assertRaises(ValueError):
                if value.startswith("BRIDGE_TOKEN="):
                    with mock.patch.dict(os.environ, {"BRIDGE_TOKEN": PLACEHOLDER_TOKEN}, clear=False):
                        load_token_default(None, allow_generate=False)
                else:
                    load_token_default(value, allow_generate=False)
        with mock.patch.dict(os.environ, {"BRIDGE_TOKEN": PLACEHOLDER_TOKEN}, clear=False):
            with self.assertRaises(ValueError):
                load_token_default(None, allow_generate=False)
        # One definition, no copies: the other modules import it.
        for module in ("setup.py", "mock_studio.py", "arena_studio.py"):
            text = (HERE / module).read_text(encoding="utf-8")
            self.assertNotIn('PLACEHOLDER_TOKEN = "arena-demo-7f3a"', text,
                             f"{module} re-defined the placeholder literal")
            self.assertIn("PLACEHOLDER_TOKEN", text, f"{module} must import the shared constant")
        self.assertEqual(len(re.findall(r'"arena-demo-7f3a"', auth_core.__file__ and
                                        (HERE / "auth_core.py").read_text(encoding="utf-8"))), 1)
        # setup.py refuses to bake a plugin with it.
        import setup as bridge_setup
        for bad in ("", PLACEHOLDER_TOKEN):
            with self.assertRaises(SystemExit):
                bridge_setup.install_plugin(bad, 8077, explicit_dir=self.tmp)

    def test_first_run_generates_a_token_instead_of_open_admin(self):
        """Pre-6.1.0: no `bridge.token` ⇒ `authenticate()` returned open *admin*."""
        from server import load_token_default, mint_owner_token
        with tempfile.TemporaryDirectory(prefix="arena-v61-token-") as tmp:
            target = Path(tmp) / "bridge.token"
            generated = mint_owner_token(target, verbose=False)
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8").strip(), generated)
            self.assertGreaterEqual(len(generated), 32, "the generated secret is too short")
            mode = target.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, f"bridge.token is {oct(mode)}, expected 0600")
            # Idempotent-by-file: a second call with the file present reuses it.
            with mock.patch("server.TOKEN_FILE", target):
                self.assertEqual(load_token_default(None, allow_generate=False), generated)
                self.assertEqual(load_token_default(None, allow_generate=True), generated)
            missing = Path(tmp) / "nope" / "bridge.token"
            with mock.patch("server.TOKEN_FILE", missing):
                self.assertEqual(load_token_default(None, allow_generate=False), "",
                                 "generation must be opt-in for embedded callers")
                fresh = load_token_default(None, allow_generate=True, verbose=False)
            self.assertGreaterEqual(len(fresh), 32)
            self.assertTrue(missing.is_file())
            self.assertEqual(missing.stat().st_mode & 0o777, 0o600)

        # And the server that results from it is not open admin.
        ctx, err = self.state.authenticate(None, is_loopback=True, required="admin")
        self.assertIsNone(ctx)
        self.assertIsNotNone(err, "an unauthenticated caller must not resolve to a context")
        self.assertEqual(err["code"], 401)
        # Open admin is reachable only by *asking* for it (`--no-auth`), which
        # `create_http_server` implements as `resolved_token = ""` on a state dir
        # with no token records. Note the fixture's own state dir is not that
        # case: it has minted read/write/admin records, and a stale registry must
        # not turn into an anonymous bypass either way.
        with tempfile.TemporaryDirectory(prefix="arena-v61-noauth-") as bare:
            open_state = bridge_server.BridgeState(token="", state_dir=Path(bare))
            ctx_open, err_open = open_state.authenticate(None, is_loopback=True, required="admin")
            self.assertIsNone(err_open)
            self.assertEqual(ctx_open["id"], "open", "explicit --no-auth still works, and says so")
            self.assertEqual(ctx_open["label"], "auth-disabled",
                             "the open context must be identifiable in the audit log")

        stale = bridge_server.BridgeState(token="", state_dir=self.tmp)
        self.assertTrue(stale.tokens.records, "the fixture state dir should hold minted tokens")
        ctx_stale, err_stale = stale.authenticate(None, is_loopback=True, required="read")
        self.assertIsNone(ctx_stale)
        self.assertEqual(err_stale["code"], 401,
                         "leftover token records must not re-open the bridge")

    # -----------------------------------------------------------------------
    # P0-S6 — kit catalogue policy, and the policy sets are live
    # -----------------------------------------------------------------------

    def test_kit_catalog_metadata_is_public_but_source_needs_read(self):
        """Pre-6.1.0: `?item=NetworkGuard` returned 5,396 chars of module source
        with no token, while every neighbouring `/api/*` route called `_require`.

        The fix is a *split*, not a blanket gate: the kit is CC0 and the
        dashboard gallery has to render before it holds a token, so a category
        listing stays public — but a listing is name/path/bytes only. Source
        comes out of `item=`/`section=`, and that needs `read`.
        """
        status, body, _ = self.raw("/api/kit/catalog?category=modules")
        self.assertEqual(status, 200, "kit metadata is CC0 and stays public")
        listing = json.loads(body)
        modules = listing.get("modules") or []
        self.assertTrue(modules, f"the public listing came back empty: {str(listing)[:200]}")
        for row in modules[:5]:
            self.assertEqual(sorted(k for k in row if k in ("content", "source", "code", "body")), [],
                             f"a public listing row carried source: {sorted(row)}")
        self.assertNotIn("local NetworkGuard", body)
        self.assertNotIn("--!strict", body, "Luau source leaked into the public listing")

        # `format=full` on a *category* is still a listing: no item, no source.
        status, body, _ = self.raw("/api/kit/catalog?category=all&format=full")
        self.assertEqual(status, 200, f"the inventory listing is metadata: {body[:160]}")
        self.assertNotIn("--!strict", body)

        status, body, _ = self.raw("/api/kit/catalog?category=modules&item=NetworkGuard")
        self.assertEqual(status, 401, f"module source was served anonymously: {body[:160]}")
        self.assertNotIn("NetworkGuard", body)

        status, body, _ = self.raw("/api/kit/catalog?category=all&section=modules")
        self.assertEqual(status, 401, f"a kit section was served anonymously: {body[:160]}")

        status, body, _ = self.raw("/api/kit/catalog?category=modules&item=NetworkGuard",
                                   token=self.read_token)
        self.assertEqual(status, 200, body[:200])
        data = json.loads(body)
        self.assertEqual(data.get("name"), "NetworkGuard")
        self.assertGreater(len(data.get("content") or ""), 500,
                           f"a read caller must get the real source: {sorted(data)}")

        status, body, _ = self.raw("/api/kit/catalog?category=all&section=modules",
                                   token=self.read_token)
        self.assertEqual(status, 200, body[:200])
        self.assertEqual(json.loads(body).get("section"), "modules")

    def test_declared_route_policy_is_enforced_and_not_dead_code(self):
        """`READ_ONLY_PATHS`/`ADMIN_PATHS` were dead: nothing read them, and
        `/api/plugin/download` sat in `READ_ONLY_PATHS` while handing out the
        owner token. They are now a floor every request is raised to."""
        import auth_core
        from auth_core import path_scope
        self.assertEqual(path_scope("/api/plugin/download"), "admin")
        self.assertEqual(path_scope("/api/tokens"), "admin")
        self.assertEqual(path_scope("/api/tokens/anything"), "admin")
        self.assertEqual(path_scope("/api/state"), "read")
        self.assertEqual(path_scope("/api/jobs/abc123"), "read")
        self.assertIsNone(path_scope("/mcp"), "routes with no declaration keep their handler's scope")
        self.assertNotIn("/api/plugin/download", auth_core.READ_ONLY_PATHS,
                         "the download route mints a credential; it must not be declared read-only")
        self.assertIn("/api/plugin/download", auth_core.ADMIN_PATHS)
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn("path_scope(", src, "server.py must consult the declared policy")
        self.assertIn("def _route_scope", src)

        # Behavioural proof: the declared admin floor wins over a handler that
        # asks for less. `/api/plugin/download`'s handler asks for admin and
        # `/api/tokens` is declared admin, so either path must refuse a write
        # token — and `/api/state`, declared read, must refuse nobody at all.
        for path, token, want in (("/api/plugin/download", self.write_token, 403),
                                  ("/api/plugin/download", self.read_token, 403),
                                  ("/api/tokens", self.write_token, 403),
                                  ("/api/tokens", self.admin_token, 200),
                                  ("/api/state", self.read_token, 200),
                                  ("/api/state", None, 401)):
            status, body, _ = self.raw(path, token=token)
            self.assertEqual(status, want, f"{path}: got {status}, want {want} — {body[:160]}")

        # Whole-surface proof, in the direction that matters. One rule covers
        # declared and undeclared routes alike: anything outside the two written-
        # down exception sets must reject an anonymous caller. The caller is
        # marked cross-site so the loopback read allowance cannot mask a handler
        # that forgot to call `_require` — that allowance is real and deliberate,
        # but it is granted by a handler, never by this table.
        public_ok = auth_core.PUBLIC_PATHS | auth_core.ROUTE_DECIDES_PATHS
        drift = []
        gated = 0
        for route_path, method, body in self.ROUTES:
            clean = route_path.split("?", 1)[0]
            if any(clean == exc or clean.startswith(exc.rstrip("/") + "/")
                   for exc in public_ok if exc != "/"):
                continue
            if clean == "/":
                continue
            gated += 1
            status, text, _ = self.raw(route_path, method=method, body=body,
                                       extra_headers=self.CROSS_SITE)
            if status not in (401, 403, 429):
                drift.append((method, route_path, path_scope(clean), status, text[:140]))
        self.assertEqual(drift, [], "reachable anonymously without a credential")
        self.assertGreaterEqual(gated, 30,
                                f"only {gated} routes were checked — the exception lists grew")

        # …and the exception lists are honest: they really are credential-free.
        for public_path in ("/", "/api/health", "/api/local-boot", "/api/kit/catalog?category=modules"):
            status, text, _ = self.raw(public_path, extra_headers=self.CROSS_SITE)
            self.assertEqual(status, 200, f"{public_path} should stay public: {text[:140]}")
            self.assertNotIn(self.OWNER, text)



class TestV701ProxyOriginAccess(unittest.TestCase):
    """A correct token must work behind a TLS-terminating preview proxy.

    The reported failure, reproduced: with a token configured, pasting the right
    token still left the console unusable. `_request_origin()` rebuilt the page
    origin as `http://<Host>` because the proxy forwarded no `X-Forwarded-Proto`,
    while the browser sent `Origin: https://<Host>`; `_is_allowed_origin()`
    compared the two strings and every `POST` was answered 403 "Origin not
    allowed" — a *credential* error message for a *scheme* mismatch, which is why
    re-pasting the token appeared to do nothing.

    The fix is narrow by design: the scheme stops being decisive when the host
    and port already match, and an Origin outside the allowlist can only be
    forgiven with an explicit opt-in *and* a credential whose role covers the
    request. Being on loopback is still not a credential (v6.1.0).
    """

    OWNER = "proxy-owner-7.0.1"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-v701-")
        self.httpd, self.state = create_http_server(
            host="127.0.0.1", port=0, token=self.OWNER, state_dir=self.tmp,
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    #: The same page seen through a proxy that rewrites Host and terminates TLS.
    PROXIED = {"Host": "preview.example.app", "Origin": "https://preview.example.app",
               "Sec-Fetch-Site": "same-origin"}
    LOCAL_PAGE = {"Sec-Fetch-Site": "same-origin"}

    def raw(self, path, method="GET", body=None, token=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def test_a_valid_token_writes_through_a_tls_terminating_proxy(self):
        """The reported bug: 403 "Origin not allowed" with a perfect token."""
        write = {"action": "server_create", "name": "Proxied Guild"}
        status, body = self.raw("/api/chat-servers", method="POST", body=write,
                                token=self.OWNER, headers=self.PROXIED)
        self.assertEqual(status, 200, body[:200])
        self.assertEqual(json.loads(body)["name"], "Proxied Guild")

        # Reads too, and the chat snapshot the client actually loads.
        for path in ("/api/chat-servers", "/api/state"):
            status, body = self.raw(path, token=self.OWNER, headers=self.PROXIED)
            self.assertEqual(status, 200, f"{path}: {status} {body[:160]}")
        status, body = self.raw("/api/chat-servers", method="POST",
                                body={"action": "chat_snapshot"}, token=self.OWNER,
                                headers=self.PROXIED)
        self.assertEqual(status, 200, body[:200])

    def test_the_scheme_is_what_changed_not_the_allowlist(self):
        """A genuinely foreign origin is still refused: the fix was narrow."""
        evil = dict(self.PROXIED, Origin="https://evil.example")
        status, body = self.raw("/api/chat-servers", method="POST",
                                body={"action": "chat_snapshot"}, token=self.OWNER,
                                headers=evil)
        self.assertEqual(status, 403, body[:200])
        self.assertIn("Origin not allowed", body)
        # …unless the operator opts in, which is still a credential-bound grant.
        self.state.trust_proxy_host = True
        status, body = self.raw("/api/chat-servers", method="POST",
                                body={"action": "chat_snapshot"}, token=self.OWNER,
                                headers=evil)
        self.assertEqual(status, 200, body[:200])

    def test_the_opt_in_never_forgives_an_anonymous_or_underprivileged_caller(self):
        """`--trust-proxy-host` is not a bypass: the token still has to be good."""
        self.state.trust_proxy_host = True
        for token in (None, "wrong-token"):
            status, body = self.raw("/api/chat-servers", method="POST",
                                    body={"action": "chat_snapshot"}, token=token,
                                    headers=dict(self.PROXIED, Origin="https://evil.example"))
            self.assertIn(status, (401, 403), f"token={token!r}: {status} {body[:160]}")

        # A read-scoped token is still a credential, so its GETs work — but a POST
        # is a write verb, and the opt-in grants only what the role covers.
        view = self.state.tokens.create("reader", role="read")
        secret = view["token"]
        status, text = self.raw("/api/chat-servers", token=secret,
                                headers=dict(self.PROXIED, Origin="https://evil.example"))
        self.assertEqual(status, 200, f"read GET: {status} {text[:160]}")
        status, text = self.raw("/api/chat-servers", method="POST",
                                body={"action": "chat_snapshot"}, token=secret,
                                headers=dict(self.PROXIED, Origin="https://evil.example"))
        self.assertEqual(status, 403, f"read POST: {status} {text[:160]}")
        self.assertIn("Origin not allowed", text)

    def test_the_opt_in_cannot_reach_agent_transport(self):
        """A proxied page must not become a remote control for Studio."""
        self.state.trust_proxy_host = True
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        status, body = self.raw("/mcp", method="POST", body=rpc, token=self.OWNER,
                                headers=dict(self.PROXIED, Origin="https://evil.example"))
        self.assertEqual(status, 403, body[:200])

    def test_loopback_is_still_not_a_credential(self):
        """v6.1.0's rule survives: the local console must be told a token."""
        self.assertEqual(self.raw("/api/chat-servers", headers=self.LOCAL_PAGE)[0], 401)
        self.assertEqual(self.raw("/api/chat-servers", method="POST", headers=self.LOCAL_PAGE,
                                  body={"action": "server_create", "name": "N"})[0], 401)

    def test_local_boot_self_fills_only_for_an_admin_caller(self):
        status, body = self.raw("/api/local-boot", headers=self.LOCAL_PAGE)
        self.assertEqual(status, 200)
        boot = json.loads(body)
        self.assertTrue(boot["local"])
        self.assertEqual(boot["token"], "", "an unknown local page gets no token")
        self.assertTrue(boot["tokenWithheld"])

        status, body = self.raw("/api/local-boot", headers=self.LOCAL_PAGE, token=self.OWNER)
        self.assertEqual(json.loads(body)["token"], self.OWNER, "an admin caller self-fills")
        # A tunnel/LAN caller is never local, whatever it claims.
        for headers in ({"CF-Connecting-IP": "203.0.113.9"},
                        {"X-Forwarded-For": "203.0.113.9"}):
            boot = json.loads(self.raw("/api/local-boot", headers=dict(self.LOCAL_PAGE, **headers),
                                       token=self.OWNER)[1])
            self.assertFalse(boot["local"], headers)
            self.assertEqual(boot["token"], "", headers)

    def test_policy_report_admits_the_origin_relaxation(self):
        report = self.state.policy_report()
        self.assertFalse(report["network"]["cors"]["trustProxyHost"])
        self.state.trust_proxy_host = True
        report = self.state.policy_report()
        self.assertTrue(report["network"]["cors"]["trustProxyHost"])
        self.assertTrue(report["network"]["cors"]["proxyHostRequiresToken"])
        self.assertIn("trust_proxy_host", [r["id"] for r in report["risks"]])


class TestV701EmbeddedPreview(unittest.TestCase):
    """A hosted preview shows the console in an iframe; `DENY` made it blank.

    Reproduced against a live bridge: every route answered 200, `/static/chat.js`
    loaded, the gate stayed hidden — and the operator still saw nothing, because
    `X-Frame-Options: DENY` / `frame-ancestors 'none'` refused the frame the
    preview embeds the app in. The fix must be opt-in and must not weaken the
    clickjacking defences of anything else.
    """

    OWNER = "frame-owner-7.0.1"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-frame-")
        self.httpd, self.state = create_http_server(
            host="127.0.0.1", port=0, token=self.OWNER, state_dir=self.tmp,
        )
        # This suite runs inside a sandbox that sets E2B_SANDBOX_ID, which arms
        # the preview wildcard. Start every case from the strict default and let
        # each test opt in to exactly what it is asserting.
        self.state.frame_ancestors = []
        self.state.frame_wildcards = []
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def headers(self, path):
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers)

    def test_default_stays_unframable(self):
        """No opt-in: the clickjacking posture is untouched.

        One deliberate exception, since v7.0.3: `/chat` is framable by *us*, because
        the dashboard shows it as a pane. Cross-site framing is still refused, and
        every other document and asset is still `'none'` / `DENY`.
        """
        for path in ("/", "/static/chat.js", "/static/chat.css"):
            status, headers = self.headers(path)
            self.assertEqual(status, 200, path)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"], path)
            self.assertEqual(headers.get("X-Frame-Options"), "DENY", path)
        status, headers = self.headers("/chat")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("frame-ancestors *", headers["Content-Security-Policy"])

    def test_opt_in_frames_only_the_named_preview_origin(self):
        self.state.frame_ancestors = ["https://8077-abc.e2b.app"]
        for path in ("/", "/chat"):
            status, headers = self.headers(path)
            self.assertEqual(status, 200, path)
            csp = headers["Content-Security-Policy"]
            self.assertIn("frame-ancestors https://8077-abc.e2b.app", csp, path)
            # The rest of the policy must not have moved.
            self.assertIn("script-src 'self'", csp)
            self.assertNotIn("frame-ancestors 'none'", csp)
            # A single exact ancestor is expressible in the legacy header too, so
            # browsers that ignore CSP still honour the same one-origin rule.
            self.assertEqual(headers.get("X-Frame-Options"), "https://8077-abc.e2b.app", path)
            # …and the clickjacking defence still covers everything else.
            self.assertNotIn("frame-ancestors *", csp)

    def test_assets_are_never_framable(self):
        """Only documents need framing; scripts and styles keep the strict header."""
        self.state.frame_ancestors = ["https://8077-abc.e2b.app"]
        for path in ("/static/chat.js", "/static/chat.css", "/static/dashboard.js"):
            status, headers = self.headers(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers.get("X-Frame-Options"), "DENY", path)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"], path)

    def test_a_preview_may_use_a_wildcard_but_never_a_bare_star(self):
        """A hosted preview hostname contains a random sandbox id, so one exact
        origin cannot be written down ahead of time. A wildcard over the preview
        domain is the compromise — and a bare `*` must never be accepted."""
        self.state.frame_ancestors = []
        self.state.frame_wildcards = ["https://*.e2b.app"]
        status, headers = self.headers("/chat")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors https://*.e2b.app", csp)
        self.assertNotIn("frame-ancestors 'none'", csp)
        self.assertNotIn("frame-ancestors *", csp, "a bare * would let any site frame us")
        # X-Frame-Options must stay a legal value; a wildcard is not one.
        self.assertIn(headers.get("X-Frame-Options"), ("SAMEORIGIN", "DENY"))
        self.assertIn("framable_wildcard", [r["id"] for r in self.state.policy_report()["risks"]])
        # The wildcard never leaks onto assets.
        _status, asset = self.headers("/static/chat.js")
        self.assertEqual(asset.get("X-Frame-Options"), "DENY")

    def test_nothing_is_armed_without_explicit_configuration(self):
        """Auto-detecting a sandbox was tried and rejected: it silently downgraded
        the posture of every bridge running in one, including correctly
        configured ones. The default must stay strict; `--preview` is the opt-in."""
        self.assertEqual(self.state.frame_ancestors, [])
        self.assertEqual(self.state.frame_wildcards, [])
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn("--preview", src)
        self.assertIn("BRIDGE_PREVIEW", src)
        self.assertNotIn("E2B_SANDBOX_ID", src,
                         "the posture must be opted into, not sniffed from the environment")

    def test_policy_report_and_risk_list_admit_the_relaxation(self):
        report = self.state.policy_report()
        self.assertEqual(report["network"]["cors"]["frameAncestors"], [])
        self.assertNotIn("framable_previews", [r["id"] for r in report["risks"]])
        self.state.frame_ancestors = ["https://8077-abc.e2b.app"]
        report = self.state.policy_report()
        self.assertEqual(report["network"]["cors"]["frameAncestors"],
                         ["https://8077-abc.e2b.app"])
        self.assertIn("framable_previews", [r["id"] for r in report["risks"]])

    def test_cli_and_env_plumbing(self):
        """`--frame-ancestors` and BRIDGE_FRAME_ANCESTORS both reach the state."""
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn("--frame-ancestors", src)
        self.assertIn("BRIDGE_FRAME_ANCESTORS", src)
        # create_http_server accepts a list or a comma-separated string.
        httpd, state = create_http_server(
            host="127.0.0.1", port=0, token=self.OWNER,
            state_dir=tempfile.mkdtemp(prefix="arena-frame2-"),
            frame_ancestors="https://a.example, https://b.example/",
        )
        try:
            self.assertEqual(state.frame_ancestors, ["https://a.example", "https://b.example"])
        finally:
            httpd.server_close()
            shutil.rmtree(str(state.state_dir), ignore_errors=True)


class TestV702NoLockOut(unittest.TestCase):
    """The operator must never be locked out of their own bridge.

    Two separate reasons a fix could look like it did not work: a credential that
    exists but the browser cannot present, and a cached `chat.js` from before the
    fix. Both are covered here.
    """

    def test_authentication_is_opt_in(self):
        """`--auth` turns it on; nothing turns it on implicitly."""
        src = (HERE / "server.py").read_text(encoding="utf-8")
        # The flag exists, and the default is off: with nothing supplied, the
        # bridge is open. v7.0.6 keeps that *and* honours a supplied credential:
        # `--token X` (which every `setup.py --tunnel` passes) must not be
        # discarded, or the tunnel gate refuses to publish and no URL appears.
        self.assertIn('"--auth"', src)
        self.assertIn("BRIDGE_AUTH", src)
        self.assertIn("no_auth=_run_without_credential(args)", src)
        self.assertIn('if (getattr(args, "token", None) or "").strip():', src)
        # With no token the console reports it directly, so no client has to guess.
        tmp = tempfile.mkdtemp(prefix="arena-noauth-")
        httpd, state = create_http_server(host="127.0.0.1", port=0, token="",
                                         state_dir=tmp, no_auth=True)
        try:
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/local-boot", timeout=10) as r:
                boot = json.load(r)
            self.assertFalse(boot["tokenRequired"])
            self.assertTrue(boot["authDisabled"])
            self.assertEqual(boot["role"], "admin")
            # …and a tokenless bridge is simply usable: the client has no gate.
            js = (HERE / "static" / "chat.js").read_text(encoding="utf-8")
            self.assertNotIn("showAuthGate", js)
        finally:
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_changed_asset_gets_a_new_url(self):
        """`?v=` used to be the release number for a whole hour. A cached copy of
        the previous `chat.js` then survived a fix — indistinguishable, from the
        server side, from "the fix did nothing"."""
        html = bridge_server.chat_html()
        imported = re.findall(r"/static/[a-z]+\.(?:js|css)\?v=([0-9a-f]+)", html)
        self.assertTrue(imported, f"no fingerprinted asset link in /chat: {html[:200]}")
        self.assertNotIn("__BRIDGE_ASSET_HASH__", html, "placeholder left in the page")
        for ref in re.findall(r"/static/([a-z]+\.(?:js|css))\?v=([0-9a-f]+)", html):
            name, token = ref
            self.assertEqual(token, bridge_server._asset_fingerprint(name),
                             f"{name} is linked with a stale hash")
        # The dashboard too, since it is the default document on `/`.
        index = bridge_server.static_asset("index.html")[0]
        self.assertNotIn("__BRIDGE_ASSET_HASH__", index)
        self.assertTrue(re.search(r"/static/dashboard\.js\?v=[0-9a-f]{12}", index))

    def test_only_fingerprinted_urls_are_immutable(self):
        """A year-long cache is only safe when the URL is content addressed."""
        self.assertTrue(bridge_server._static_immutable("/static/chat.js?v=4db56e239a3e"))
        # The release number is NOT content addressed: it must revalidate.
        self.assertFalse(bridge_server._static_immutable("/static/chat.js?v=8.5.0"))
        self.assertFalse(bridge_server._static_immutable("/static/chat.js"))
        self.assertFalse(bridge_server._static_immutable("/static/chat.js?v=abc"))

    def test_the_served_headers_match_that_rule(self):
        tmp = tempfile.mkdtemp(prefix="arena-cache-")
        httpd, state = create_http_server(host="127.0.0.1", port=0, token="",
                                         state_dir=tmp, no_auth=True)
        try:
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            def cache_of(path):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
                    return r.headers.get("Cache-Control", "")
            stamp = bridge_server._asset_fingerprint("chat.js")
            self.assertIn("immutable", cache_of(f"/static/chat.js?v={stamp}"))
            self.assertIn("must-revalidate", cache_of("/static/chat.js"))
            # Documents are never cached.
            self.assertIn("no-store", cache_of("/chat"))
            self.assertIn("no-store", cache_of("/"))
        finally:
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


class TestV703ChatInDashboard(unittest.TestCase):
    """The chat must open inside the dashboard, not in a new document.

    The old Chat button called `window.open('/chat', '_blank')`: a separate document with its
    own boot, its own storage and its own gate. That is the "it opened a new tab
    and asked me for the token again" report. The pane is now an iframe in the
    dashboard, and three things have to hold for it to work: the document must be
    framable *by us*, it must never show its own gate, and it must inherit the
    dashboard's session.
    """

    OWNER = "pane-owner-7.0.3"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-pane-")
        self.httpd, self.state = create_http_server(
            host="127.0.0.1", port=0, token=self.OWNER, state_dir=self.tmp,
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def headers(self, path, token=None):
        hdrs = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(self.base + path, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8", "replace")

    def post_json(self, path, payload, token=None):
        hdrs = {"Content-Type": "application/json"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"),
                                     headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def test_the_dashboard_can_frame_the_chat_pane(self):
        """`frame-ancestors 'none'` made the pane blank while the server was fine."""
        status, headers, _ = self.headers("/chat")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN")
        # Nothing else became framable, and no asset did.
        for path in ("/", "/static/chat.js", "/static/dashboard.js"):
            _s, other, _b = self.headers(path)
            self.assertIn("frame-ancestors 'none'", other["Content-Security-Policy"], path)
            self.assertEqual(other.get("X-Frame-Options"), "DENY", path)

    def test_a_hosted_preview_wins_over_the_same_origin_default(self):
        """When the outer dashboard is itself framed by a preview, the pane keeps
        that wider allowance — otherwise the inner frame is refused again."""
        self.state.frame_wildcards = ["https://*.e2b.app"]
        _s, headers, _ = self.headers("/chat")
        self.assertIn("frame-ancestors https://*.e2b.app",
                      headers["Content-Security-Policy"])

    def test_tab_eleven_is_a_pane_not_a_popup(self):
        _s, _h, html = self.headers("/")
        self.assertIn('id="tab-chat"', html)
        self.assertIn('id="chat-frame"', html)
        # The chat tab and the header button both switch tabs in place.
        chat_tabs = re.findall(r'data-act="(\w+)"[^>]*data-args=.\["chat"\]', html)
        self.assertEqual(chat_tabs, ["showTab", "showTab"],
                         f"the chat entry points must not open a new document: {chat_tabs}")
        js = (HERE / "static" / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("function loadChatPane", js)
        self.assertIn("?embed=1", js, "the pane must tell chat.js it is embedded")
        # A pop-out still exists, but only as an explicit button.
        self.assertIn("openChatWindow", js)

    def test_the_client_has_no_token_gate_at_all(self):
        """v7.0.4: not "the pane hides the gate" — there is no gate to hide.

        The operator asked for the gate to be removed rather than restricted, and a
        gate that keeps reappearing in a cached client is worse than the credential
        it was protecting: the bridge still authorises every request on its own.
        """
        html = (HERE / "static" / "chat.html").read_text(encoding="utf-8")
        js = (HERE / "static" / "chat.js").read_text(encoding="utf-8")
        css = (HERE / "static" / "chat.css").read_text(encoding="utf-8")
        for needle in ("auth-gate", "auth-token", "auth-submit"):
            self.assertNotIn(needle, html, f"{needle} is still in the page markup")
        for needle in ("showAuthGate", "hideAuthGate", "submitAuth", "auth-gate",
                       "auth-token", "auth-submit"):
            self.assertNotIn(needle, js, f"{needle} is still in the client logic")
        self.assertNotIn(".auth-gate", css, "the gate styles have nothing left to style")
        # A refusal must still be *reported*, not silently swallowed.
        self.assertIn("toast(err.message", js)

    def test_canonical_board_dm_post_round_trips_through_the_chat_http_api(self):
        status, raw = self.post_json("/api/chat-servers", {
            "action": "dm_post", "dmId": "board", "role": "operator",
            "sender": "Operator", "text": "HTTP board reply",
        }, token=self.OWNER)
        self.assertEqual(status, 200, raw)
        posted = json.loads(raw)
        self.assertIsNone(posted["to"])

        status, _headers, raw = self.headers("/api/chat-servers?dmId=board&limit=200", token=self.OWNER)
        self.assertEqual(status, 200, raw)
        snapshot = json.loads(raw)
        self.assertEqual(snapshot["activeDm"]["id"], "board")
        self.assertTrue(any(message["body"] == "HTTP board reply" for message in snapshot["messages"]))
        status, _headers, raw = self.headers("/api/events?once=1&kinds=chat.", token=self.OWNER)
        self.assertEqual(status, 200)
        events = json.loads(raw)["events"]
        self.assertTrue(any(event["kind"] == "chat.message" and
                            event["data"].get("id") == posted["id"] and
                            event["data"].get("dmId") == "board" for event in events), events)

    def test_channel_posts_from_the_chat_api_and_agent_bus_reach_the_sse_stream(self):
        """The UI subscribes to `chat.*`; an older bridge only emitted
        `channel.message`, so agent/MCP posts were delayed until the next poll."""
        channel = self.state.bus.chat_snapshot()["activeChannel"]

        status, raw = self.post_json("/api/chat-servers", {
            "action": "channel_post", "channelId": channel["id"], "role": "operator",
            "sender": "Operator", "text": "from the chat composer",
        }, token=self.OWNER)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        status, _headers, events_raw = self.headers("/api/events?once=1&kinds=chat.", token=self.OWNER)
        self.assertEqual(status, 200)
        events = json.loads(events_raw)["events"]
        self.assertTrue(any(e["kind"] == "chat.message" and e["data"].get("id") == first["id"]
                            for e in events), events)

        # MCP's in-process `agent_bus` path and remote `/api/bus` must publish
        # the same event kind, not rely on an API-only side channel.
        status, raw = self.post_json("/api/bus", {
            "action": "channel_post", "channelId": channel["id"], "role": "operator",
            "sender": "Operator", "text": "from agent_bus",
        }, token=self.OWNER)
        self.assertEqual(status, 200, raw)
        second = json.loads(raw)
        self.state.direct_dispatch("bus", {"action": "channel_post", "channelId": channel["id"],
                                            "role": "operator", "sender": "Operator",
                                            "text": "in-process MCP"})
        status, raw = self.post_json("/api/bus", {
            "action": "post", "from": "Legacy bus agent", "body": "mailbox broadcast",
        }, token=self.OWNER)
        self.assertEqual(status, 200, raw)
        mailbox = json.loads(raw)
        self.assertIsNone(mailbox["to"])
        status, _headers, events_raw = self.headers("/api/events?once=1&kinds=chat.", token=self.OWNER)
        events = json.loads(events_raw)["events"]
        ids = {e["data"].get("id") for e in events if e["kind"] == "chat.message"}
        self.assertIn(second["id"], ids, events)
        self.assertIn(mailbox["id"], ids, events)
        self.assertGreaterEqual(len(ids), 4, events)

    def test_a_supplied_token_is_never_discarded(self):
        """v7.0.2 made auth opt-in, and `not bool(args.auth)` threw away a token the
        caller *supplied*: `--token X` and `setup.py --tunnel` (which always passes
        one) both started an open bridge. `tunnel_action` then refused to publish
        an unauthenticated bridge, so `setup.py --tunnel` printed no cloudflared
        URL at all — "it doesnt show up anymore".

        The resolution order is the contract: an explicit opt-out wins, then a
        supplied credential, then `--auth` (mint one), then open.
        """
        import argparse
        import server as srv_mod
        resolve = srv_mod._run_without_credential

        def args(**kw):
            base = {"no_auth": False, "no_generate_token": False, "token": None, "auth": False}
            base.update(kw)
            return argparse.Namespace(**base)

        saved_tok = os.environ.pop("BRIDGE_TOKEN", None)
        try:
            self.assertFalse(resolve(args(token="explicit")),
                             "an explicit --token must be honoured, not discarded")
            self.assertTrue(resolve(args(no_auth=True, token="explicit")),
                            "--no-auth is an explicit opt-out and must win")
            self.assertTrue(resolve(args(no_generate_token=True, token="x")))
            self.assertFalse(resolve(args(auth=True)), "--auth with nothing supplied mints one")
            # Nothing supplied and no --auth: open, local-only (v7.0.2's intent).
            import unittest.mock as mock
            with mock.patch.object(srv_mod, "TOKEN_FILE", Path(tempfile.mkdtemp()) / "absent.token"):
                self.assertTrue(resolve(args()))
        finally:
            if saved_tok is not None:
                os.environ["BRIDGE_TOKEN"] = saved_tok

        # And the wiring actually uses it.
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn("no_auth=_run_without_credential(args)", src)

    def test_a_token_configured_bridge_publishes_its_tunnel(self):
        """The reported symptom, end to end: no token on the state meant the tunnel
        gate refused (`Refusing to expose the bridge publicly without a token`),
        and the terminal never printed a URL."""
        tmp = tempfile.mkdtemp(prefix="arena-tun-")
        httpd, state = create_http_server(host="127.0.0.1", port=0, token="tok_test_value",
                                         state_dir=tmp, no_auth=False)
        try:
            self.assertTrue(state.token, "the supplied token must be on the state")
            status = state.tunnel_action({"action": "start"})
            # It must not be refused *for lacking a credential*. (This sandbox has
            # no cloudflared, so the honest answer here is `no_binary` — which also
            # proves the new diagnosis names the real cause instead of `stopped`.)
            self.assertNotEqual(status.get("security"), "blocked_no_token",
                                f"a tokened bridge must be allowed to publish: {status.get('lastError')}")
            self.assertIn(status.get("state"), ("starting", "online", "blocked", "unavailable"))
            if status.get("state") == "blocked":
                self.assertEqual(status.get("lastErrorCode"), "no_binary")
                self.assertTrue(status.get("remedy"), "a blocked tunnel must say what to do")
        finally:
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_tunnel_that_will_not_start_says_why(self):
        """The reported bug's *shape*: `start` left the supervisor untouched and the
        caller had nothing to print. Every no-op must now carry a reason and a
        remedy, because "no cloudflare link and no error" is undiagnosable."""
        import tunnel_manager
        tmp = tempfile.mkdtemp(prefix="arena-tun-why-")
        httpd, state = create_http_server(host="127.0.0.1", port=0, token="tok_why_value",
                                         state_dir=tmp, no_auth=False)
        try:
            # No binary on PATH in CI: the answer must name that, not "stopped".
            with unittest.mock.patch("shutil.which", return_value=None):
                state.tunnel.binary = None
                status = state.tunnel_action({"action": "start"})
            # `unavailable` is the manager's honest answer; the *reason* and the
            # remedy are what make it actionable, and the GET must agree.
            self.assertEqual(status.get("state"), "unavailable", status)
            report = state.tunnel_report()
            self.assertEqual(report.get("lastErrorCode"), "no_binary", report)
            self.assertIn("cloudflared", report.get("remedy", ""))
            self.assertIn("cloudflared", report.get("lastError", ""))
            # An explicit start is itself a request, so it must attempt, not short-circuit.
            self.assertTrue(state.tunnel.requested)
            # A reason always has something actionable attached.
            for code in ("blocked_no_token", "no_binary", "not_requested"):
                self.assertTrue(__import__("server")._tunnel_remedy(code), code)
            # A named tunnel reaches the edge with no URL to scrape; that must be
            # reported as a specific reason, not "no public URL yet" forever.
            named = tunnel_manager.TunnelManager(port=1, state_dir=tmp,
                                                named_token="A" * 64)
            named.state = "online"
            self.assertEqual(named.status().get("publicUrl"), None)
            self.assertTrue(named.status().get("named"))

            # A live supervisor is not "blocked": a restart in progress must pass through.
            mgr = tunnel_manager.TunnelManager(port=1, binary="/bin/true", state_dir=tmp)
            mgr.binary = "/bin/true"
            self.assertEqual(mgr.start_block_reason(), "not_requested",
                             "a manager nobody started must say so, not claim a failed start")
            mgr.requested = True
            self.assertEqual(mgr.start_block_reason(), "not_started")
            mgr.user_public_url = "https://example.test"
            self.assertEqual(mgr.start_block_reason(), "", "an external URL needs no supervisor")
        finally:
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_local_console_collects_its_own_credential_without_a_paste(self):
        """`setup.py --tunnel` configures a token, so the local console used to need
        `bridge.token` copied out of a file and pasted in — on the machine that owns
        it. A one-shot ticket fixes that without making the bridge open and without
        ever showing the owner credential to an anonymous caller."""
        import http.client
        tmp = tempfile.mkdtemp(prefix="arena-boot-")
        httpd, state = create_http_server(host="127.0.0.1", port=0, token="tok_boot_value",
                                         state_dir=tmp, no_auth=False)
        try:
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            def post(payload, headers=None, host=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                hdrs = {"Host": host or f"127.0.0.1:{port}",
                        "Content-Type": "application/json"}
                hdrs.update(headers or {})
                conn.request("POST", "/api/local-bootstrap", body=json.dumps(payload), headers=hdrs)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", "replace")
                conn.close()
                try:
                    return resp.status, json.loads(body)
                except ValueError:
                    return resp.status, body

            local = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "document"}

            # Nothing at all is handed out to a tunnel/LAN-shaped request.
            for why, headers, host in (
                ("cross-site", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}, None),
                ("tunnel Host", {}, "abc.trycloudflare.com"),
                ("proxied peer", {"X-Forwarded-For": "203.0.113.9"}, None),
                ("subresource", {"Sec-Fetch-Dest": "empty"}, None),
            ):
                status, body = post({}, headers, host)
                self.assertEqual(status, 403, f"{why} must not mint a ticket: {body}")
                self.assertNotIn("ticket", json.dumps(body))

            # The real console flow: mint a ticket, redeem it exactly once.
            status, minted = post({}, local)
            self.assertEqual(status, 200, minted)
            ticket = minted.get("ticket")
            self.assertTrue(ticket, f"the local console must get a ticket: {minted}")
            self.assertNotIn("tok_boot_value", json.dumps(minted), "the mint must not carry the credential")
            status, redeemed = post({"ticket": ticket})
            self.assertEqual(status, 200, redeemed)
            self.assertEqual(redeemed.get("token"), "tok_boot_value")
            status, again = post({"ticket": ticket})
            self.assertEqual(status, 401, f"a ticket must be single-use: {again}")

            # Redeeming from a non-local request is refused even with a live ticket.
            status, t3 = post({}, local)
            self.assertEqual(post({"ticket": t3["ticket"]}, {"Sec-Fetch-Site": "cross-site"})[0], 403,
                             "a ticket must not redeem off-machine")
            self.assertEqual(post({"ticket": t3["ticket"]}, {}, "abc.trycloudflare.com")[0], 403)
            # …and it is still usable from where it was minted.
            self.assertEqual(post({"ticket": t3["ticket"]})[0], 200)

            # Outstanding tickets are capped: reloads must not accumulate them, and
            # the newest one has to keep working when the cap is hit.
            for _ in range(20):
                post({}, local)
            with state._boot_ticket_lock:
                self.assertLessEqual(len(state._boot_tickets), state.MAX_BOOT_TICKETS)
            status, newest = post({}, local)
            self.assertEqual(post({"ticket": newest["ticket"]})[0], 200,
                             "eviction must not take the ticket just handed out")

            # A bogus or expired ticket is refused, and expiry is enforced.
            self.assertEqual(post({"ticket": "not-a-ticket"})[0], 401)
            status, t2 = post({}, local)
            with state._boot_ticket_lock:
                state._boot_tickets[t2["ticket"]]["exp"] = 0.0
            self.assertEqual(post({"ticket": t2["ticket"]})[0], 401, "an expired ticket must not redeem")

            # The invariant that matters: an anonymous caller still gets no owner
            # credential from the console payload, even from loopback.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/api/local-boot", headers={"Host": f"127.0.0.1:{port}"})
            boot = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertEqual(boot["token"], "", "an anonymous caller must never see the owner token")
            self.assertTrue(boot["tokenRequired"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_stylesheet_can_paint_a_hidden_overlay(self):
        """v7.0.5: `hidden` is a UA rule, so any component rule that sets
        `display` outranks it.

        That is how a full-screen `.modal-backdrop` (position:fixed; inset:0)
        stayed painted over the whole app while carrying `hidden` — the operator
        could see the UI but every click landed on the backdrop. It is not a
        z-index bug and no amount of JS toggling fixes it. Both sheets must keep
        one unconditional `!important` guard, and no other rule in either sheet
        may outrank it with its own `!important` display.
        """
        for name in ("chat.css", "dashboard.css"):
            css = (HERE / "static" / name).read_text(encoding="utf-8")
            guards = re.findall(r"\[hidden\]\s*\{[^}]*display\s*:\s*none\s*!important", css)
            self.assertTrue(guards, f"{name} has no `[hidden] {{ display:none !important }}` guard")
            others = [ln for ln in css.splitlines()
                      if "!important" in ln and "display" in ln and "[hidden]" not in ln]
            self.assertEqual(others, [], f"{name} outranks its own hidden guard: {others}")
        # Every element the dashboard toggles via `hidden` must have a class that
        # sets a display mode — i.e. every one of them would have been visible
        # without the guard. This keeps the guard from being deleted as "unused".
        html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        css = (HERE / "static" / "dashboard.css").read_text(encoding="utf-8")
        shown = []
        for tag in re.findall(r"<[^>]*\bhidden\b[^>]*>", html):
            if "aria-hidden" in tag:
                continue
            cls = re.search(r'class="([^"]*)"', tag)
            for c in (cls.group(1).split() if cls else []):
                if re.search(r"\." + re.escape(c) + r"\s*(?:,[^{]*)?\{[^}]*display\s*:\s*(?!none)", css):
                    shown.append(c)
        self.assertTrue(shown, "expected at least one `hidden` element with a display rule")
        # The full-screen backdrop is the specific hazard: inside an embedded
        # pane it must be contained by its own box, never the host document.
        chat_css = (HERE / "static" / "chat.css").read_text(encoding="utf-8")
        self.assertIn("body.is-embedded .modal-backdrop", chat_css,
                      "an embedded pane must not paint a fixed overlay over the host")

    def test_the_page_loads_even_when_the_bridge_refuses_it(self):
        """The failure mode we replaced: a dead overlay over a working bridge. The
        strip must always clear, whatever the API answers."""
        js = (HERE / "static" / "chat.js").read_text(encoding="utf-8")
        # `is-loading` is cleared before any request, not only on success.
        self.assertIn("$('app').classList.remove('is-loading');\n    refresh()", js)

    def test_the_pane_inherits_the_dashboard_session(self):
        """The pane stores the credential the dashboard puts in its URL, then uses
        it like any other client. A query token is NOT accepted by the API — the
        dashboard passes it once, for the document, and chat.js keeps it."""
        status, _h, _b = self.headers(f"/chat?embed=1&token={self.OWNER}")
        self.assertEqual(status, 200)
        js = (HERE / "static" / "chat.js").read_text(encoding="utf-8")
        self.assertIn("params.get('token')", js, "the pane must read the handed-over token")
        self.assertIn("setToken(urlToken)", js)
        # With the credential, the pane's data is served…
        status, _h, _b = self.headers("/api/chat-servers", token=self.OWNER)
        self.assertEqual(status, 200)
        # …without it, refused.
        status, _h, _b = self.headers("/api/chat-servers")
        self.assertEqual(status, 401)
        # A query token on a route that does not accept one must not be honoured
        # broadly: only the documented acceptors take it.
        status, _h, _b = self.headers(f"/api/tokens?token={self.OWNER}")
        self.assertIn(status, (401, 403))


class TestV61ManifestIntegrity(unittest.TestCase):
    """P1-B3 / P3-T4 / P3-T6 — the asset manifest is regenerable, idempotent,
    non-mutating under `check=True`, and agrees with the committed tree.

    `update_repo_asset_manifest` used to write both of its files in place and to
    raise `KeyError: 'relPath'` halfway through when a lock row had no path, which
    left a partially applied manifest behind *after* the image was already on
    disk. Both files are now replaced atomically, a pathless row is emitted with
    an empty `relPath`, and every interpolated value is escaped as a Luau literal.
    """

    @staticmethod
    def _png(size=4, rgba=(200, 30, 30, 255)):
        from image_pipeline import encode_png_rgba
        return encode_png_rgba(size, size, bytes(rgba) * (size * size))

    def _kit(self, tmp):
        kit = Path(tmp)
        (kit / "assets" / "images" / "ui").mkdir(parents=True)
        (kit / "modules").mkdir(parents=True)
        return kit

    def test_manifest_regeneration_is_byte_identical_and_only_writes_on_change(self):
        from image_pipeline import update_repo_asset_manifest
        with tempfile.TemporaryDirectory(prefix="arena-v61-manifest-") as tmp:
            kit = self._kit(tmp)
            (kit / "assets" / "images" / "ui" / "icon_a.png").write_bytes(self._png())
            # A name with a space and a duplicate basename in another folder:
            # both used to be able to alias one key and silently drop an asset.
            (kit / "assets" / "images" / "vfx").mkdir()
            (kit / "assets" / "images" / "vfx" / "icon a.png").write_bytes(self._png(6, (10, 200, 10, 255)))
            lock = kit / "assets" / "asset-lock.json"
            lua = kit / "modules" / "Assets.lua"

            with mock.patch("image_pipeline.find_kit_root", return_value=kit):
                first = update_repo_asset_manifest()
                self.assertTrue(first["checked"] is False)
                self.assertEqual(sorted(first["drift"]), ["Assets.lua", "asset-lock.json"])
                self.assertEqual(first["written"], first["drift"], "the first run creates both files")
                lock_bytes, lua_bytes = lock.read_bytes(), lua.read_bytes()
                lock_mtime, lua_mtime = lock.stat().st_mtime_ns, lua.stat().st_mtime_ns

                second = update_repo_asset_manifest()
                self.assertEqual(second["drift"], [], "a second run with no change must be a no-op")
                self.assertEqual(second["written"], [])
                self.assertEqual(lock.read_bytes(), lock_bytes, "asset-lock.json is byte-identical")
                self.assertEqual(lua.read_bytes(), lua_bytes, "Assets.lua is byte-identical")
                self.assertEqual(lock.stat().st_mtime_ns, lock_mtime, "an unchanged file must not be rewritten")
                self.assertEqual(lua.stat().st_mtime_ns, lua_mtime)
                self.assertGreaterEqual(second["count"], 2)
                # Two files that would alias on basename keep distinct keys.
                self.assertEqual(len(second["images"]), second["count"])

                # A new asset is drift, and `check=True` reports it without
                # touching either file — which is what CI needs.
                (kit / "assets" / "images" / "ui" / "icon_c.png").write_bytes(self._png(8, (20, 20, 220, 255)))
                probe = update_repo_asset_manifest(check=True)
                self.assertFalse(probe["ok"])
                self.assertEqual(sorted(probe["drift"]), ["Assets.lua", "asset-lock.json"])
                self.assertEqual(probe["written"], [], "check mode must not write")
                self.assertTrue(probe["checked"])
                self.assertEqual(lock.read_bytes(), lock_bytes, "check mode wrote to asset-lock.json")
                self.assertEqual(lua.read_bytes(), lua_bytes, "check mode wrote to Assets.lua")
                self.assertEqual(lock.stat().st_mtime_ns, lock_mtime)

                applied = update_repo_asset_manifest()
                self.assertEqual(sorted(applied["drift"]), ["Assets.lua", "asset-lock.json"])
                self.assertGreaterEqual(applied["count"], 3)
                self.assertTrue(update_repo_asset_manifest(check=True)["ok"],
                                "after a real run the tree and the manifest agree")

    def test_a_pathless_or_hostile_lock_row_cannot_break_regeneration(self):
        from image_pipeline import update_repo_asset_manifest
        with tempfile.TemporaryDirectory(prefix="arena-v61-manifest-") as tmp:
            kit = self._kit(tmp)
            (kit / "assets" / "images" / "ui" / "real.png").write_bytes(self._png())
            lock = kit / "assets" / "asset-lock.json"
            lock.write_text(json.dumps({
                "version": 1,
                "images": {
                    # A row written before `relPath` existed: this is the KeyError.
                    "legacy_row": {"key": "legacy_row", "bytes": 12, "width": 2, "height": 2},
                    # A row whose key and URI would break out of a Luau literal.
                    'bad"key': {"key": 'bad"key', "relPath": 'x", evil = "y',
                                "localUri": 'rbxasset://a"b'},
                },
                "audio": {},
            }, indent=2), encoding="utf-8")

            with mock.patch("image_pipeline.find_kit_root", return_value=kit):
                out = update_repo_asset_manifest()  # must not raise
                lua = (kit / "modules" / "Assets.lua").read_text(encoding="utf-8")
                self.assertIn("real =", lua)
                # A row with no usable URI is left out rather than emitted as "".
                self.assertNotIn("legacy_row", lua)
                # The injected Luau must not survive as code, and no raw quote may
                # break a literal open.
                self.assertNotIn('evil = "y"', lua)
                self.assertNotIn('bad"key', lua)
                for line in lua.splitlines():
                    body = line.strip()
                    if not body.endswith('",') and not body.endswith('"'):
                        continue  # a table row (`key = { ... }`), not a string literal
                    value = body.rstrip(",").split("= ", 1)[1]
                    self.assertTrue(len(value) >= 2 and value[0] == value[-1] == '"', body)
                    # The only quote allowed inside a Luau literal is an escaped one.
                    inner = value[1:-1]
                    self.assertNotIn('"', inner.replace(chr(92) + chr(34), ""), body)
                # The lock keeps the legacy row (it is data, not an error)…
                after = json.loads(lock.read_text(encoding="utf-8"))
                self.assertIn("legacy_row", after["images"])
                self.assertEqual(after["images"].get("legacy_row", {}).get("bytes"), 12)
                # …and a second run is still a no-op, so the odd row is stable.
                self.assertEqual(update_repo_asset_manifest()["drift"], [])
                self.assertEqual(out["count"], len(after["images"]))

    def test_the_committed_kit_manifest_matches_the_tree(self):
        """The reason `check=True` exists: a stale `asset-lock.json`/`Assets.lua`
        is a CI failure, not something an operator discovers in Studio. This also
        catches a test that writes into the real kit and forgets to clean up."""
        from image_pipeline import update_repo_asset_manifest
        result = update_repo_asset_manifest(check=True)
        self.assertTrue(result["checked"])
        self.assertEqual(result["drift"], [],
                         f"committed manifest drifted from the tree: {result['drift']} "
                         f"(run update_repo_asset_manifest() and commit, or remove the stray file)")
        self.assertGreaterEqual(result["count"], 3700)
        self.assertGreaterEqual(result["audioCount"], 45)


class TestV61SnapshotRestore(unittest.TestCase):
    """P1-B2 — `manage_snapshots(action='restore')` rebuilt every target by
    splitting the snapshot's dotted path, so a script whose *own name* contains a
    dot ("A.B", "Part 1.5", "UI.Shell") was written under an invented parent with
    a truncated name, and the bare loop reported nothing when a write failed
    mid-way. Restore now uses the parent/name the peer reported at snapshot time,
    collects a per-script report, and honours `stopOnError`/`dryRun`.
    """

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "snap-restore-secret"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-v61-snap-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=cls.port, token=cls.token, state_dir=cls.state_dir)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(
            target=run_mock_loop, args=(cls.base_url, cls.token, cls.stop_mock), daemon=True)
        cls.mock_thread.start()
        for _ in range(80):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)
        cls.client = BridgeClient(base_url=cls.base_url, token=cls.token)

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.state._reaper_stop.set()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.state_dir, ignore_errors=True)

    def tool(self, name: str, args: dict) -> dict:
        return execute_tool(self.client, name, args)

    def live_scripts(self, root: str) -> dict:
        """`{full path: entry}` straight from the peer's own traversal — reading by
        dotted path would be as ambiguous as the bug under test."""
        job = self.client.submit_job("hash_scripts", {"root": root}, wait=30.0, dm="edit")
        self.assertEqual(job.get("status"), "done", msg=json.dumps(job)[:600])
        return {e["path"]: e for e in job["result"]["scripts"]}

    def test_restore_keeps_dotted_names_and_their_real_parents(self):
        built = self.tool("build_tree", {"parent": "ServerScriptService", "tree": [{
            "name": "DotCase", "className": "Folder", "replaceExisting": True, "children": [
                {"name": "A.B", "className": "ModuleScript", "source": "-- v1 dotted\nreturn 1\n"},
                {"name": "X", "className": "Folder", "children": [
                    {"name": "Part 1.5", "className": "ModuleScript", "source": "-- v1 spaced\nreturn 2\n"},
                ]},
            ],
        }]})
        self.assertEqual(built["count"], 1)

        snap = self.tool("manage_snapshots", {
            "action": "create", "root": "ServerScriptService.DotCase", "label": "dotcase"})
        sid = snap["id"]

        # 1. The snapshot itself records the name and parent the peer reported,
        #    which is the only unambiguous form of a dotted full name.
        got = self.tool("manage_snapshots", {"action": "get", "snapshotId": sid})
        by_path = {e["path"]: e for e in got["scripts"]}
        self.assertEqual(sorted(by_path), [
            "ServerScriptService.DotCase.A.B",
            "ServerScriptService.DotCase.X.Part 1.5",
        ])
        self.assertEqual(by_path["ServerScriptService.DotCase.A.B"]["name"], "A.B")
        self.assertEqual(by_path["ServerScriptService.DotCase.A.B"]["parent"], "ServerScriptService.DotCase")
        self.assertEqual(by_path["ServerScriptService.DotCase.X.Part 1.5"]["name"], "Part 1.5")
        self.assertEqual(by_path["ServerScriptService.DotCase.X.Part 1.5"]["parent"],
                         "ServerScriptService.DotCase.X")
        v1_hashes = {p: e["hash"] for p, e in by_path.items()}

        # 2. Break both scripts, then restore.
        for parent, name in (("ServerScriptService.DotCase", "A.B"),
                             ("ServerScriptService.DotCase.X", "Part 1.5")):
            self.tool("write_script", {"parent": parent, "name": name, "className": "ModuleScript",
                                       "source": "-- v2 broken\n", "validateSyntax": False})
        broken = self.live_scripts("ServerScriptService.DotCase")
        self.assertNotEqual(broken["ServerScriptService.DotCase.A.B"]["hash"],
                            v1_hashes["ServerScriptService.DotCase.A.B"])

        res = self.tool("manage_snapshots", {"action": "restore", "snapshotId": sid})
        self.assertTrue(res["ok"], msg=json.dumps(res)[:800])
        self.assertEqual(res["restoredCount"], 2)
        self.assertEqual(res["failedCount"], 0)
        self.assertEqual(res["notAttemptedCount"], 0)
        self.assertEqual([(r["parent"], r["name"], r["legacySplit"]) for r in res["results"]],
                         [("ServerScriptService.DotCase", "A.B", False),
                          ("ServerScriptService.DotCase.X", "Part 1.5", False)])

        # 3. Exact names, exact parents, v1 sources back — and no invented "A"/"B".
        after = self.live_scripts("ServerScriptService.DotCase")
        self.assertEqual(sorted(after), sorted(v1_hashes))
        self.assertEqual({p: e["hash"] for p, e in after.items()}, v1_hashes)
        self.assertEqual([e["name"] for e in after.values()], ["A.B", "Part 1.5"])
        diff = self.tool("manage_snapshots", {"action": "diff", "snapshotId": sid})
        self.assertEqual(diff["changes"], [], msg=json.dumps(diff)[:600])

    def test_a_mid_restore_failure_is_reported_and_stopOnError_halts(self):
        tree = [{"name": f"F{i}", "className": "Folder", "children": [
            {"name": f"S{i}", "className": "ModuleScript", "source": f"-- v1 S{i}\nreturn {i}\n"}]}
            for i in range(1, 6)]
        self.tool("build_tree", {"parent": "ServerScriptService", "tree": [
            {"name": "FailCase", "className": "Folder", "replaceExisting": True, "children": tree}]})
        sid = self.tool("manage_snapshots", {
            "action": "create", "root": "ServerScriptService.FailCase", "label": "failcase"})["id"]
        order = [e["path"] for e in self.tool("manage_snapshots", {"action": "get", "snapshotId": sid})["scripts"]]
        self.assertEqual(order, [f"ServerScriptService.FailCase.F{i}.S{i}" for i in range(1, 6)])

        # Item 3 of 5 cannot be written: its parent folder is gone.
        self.tool("delete_instance", {"paths": ["ServerScriptService.FailCase.F3"]})

        res = self.tool("manage_snapshots", {"action": "restore", "snapshotId": sid})
        self.assertFalse(res["ok"])
        self.assertEqual(res["restoredCount"], 2, msg=json.dumps(res)[:800])
        self.assertEqual(res["failedCount"], 1)
        self.assertEqual(res["notAttemptedCount"], 2)
        self.assertEqual(len(res["results"]), 3, "nothing after the failure was attempted")
        self.assertEqual([r["path"] for r in res["results"]], order[:3])
        self.assertFalse(res["results"][2]["ok"])
        self.assertIn("path not found", res["results"][2]["error"])
        self.assertEqual(res["failed"], [order[2]])
        self.assertEqual(res["notAttempted"], order[3:])
        self.assertTrue(any("stopOnError" in w for w in res["warnings"]), res["warnings"])
        live = self.live_scripts("ServerScriptService.FailCase")
        self.assertNotIn(order[2], live)
        self.assertIn(order[3], live, "S4 must be untouched, not half-written")

        # stopOnError=false attempts the rest and still names the failure.
        res_all = self.tool("manage_snapshots", {"action": "restore", "snapshotId": sid,
                                                 "stopOnError": False})
        self.assertEqual(res_all["restoredCount"], 4)
        self.assertEqual(res_all["failedCount"], 1)
        self.assertEqual(res_all["notAttemptedCount"], 0)
        self.assertEqual(len(res_all["results"]), 5)
        self.assertEqual([r["path"] for r in res_all["results"] if not r["ok"]], [order[2]])

    def test_dry_run_restore_plans_without_writing_and_legacy_entries_are_flagged(self):
        self.tool("build_tree", {"parent": "ServerScriptService", "tree": [
            {"name": "DryCase", "className": "Folder", "replaceExisting": True, "children": [
                {"name": "D1", "className": "ModuleScript", "source": "-- v1 dry\nreturn 1\n"}]}]})
        sid = self.tool("manage_snapshots", {
            "action": "create", "root": "ServerScriptService.DryCase", "label": "drycase"})["id"]
        self.tool("write_script", {"parent": "ServerScriptService.DryCase", "name": "D1",
                                   "className": "ModuleScript", "source": "-- v2 dry\n",
                                   "validateSyntax": False})
        v2 = self.live_scripts("ServerScriptService.DryCase")["ServerScriptService.DryCase.D1"]["hash"]

        dry = self.tool("manage_snapshots", {"action": "restore", "snapshotId": sid, "dryRun": True})
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["restoredCount"], 1)
        self.assertEqual(dry["failedCount"], 0)
        self.assertTrue(all(r["dryRun"] and r["ok"] for r in dry["results"]))
        self.assertTrue(any("dryRun" in w for w in dry["warnings"]), dry["warnings"])
        still = self.live_scripts("ServerScriptService.DryCase")["ServerScriptService.DryCase.D1"]["hash"]
        self.assertEqual(still, v2, "dryRun wrote to Studio")

        # A snapshot written before 6.1.0 carries no parent/name: the dotted split
        # is still used, but the caller is told instead of finding out later.
        legacy = self.client.snapshots_action("save", {
            "root": "ServerScriptService.DryCase",
            "label": "legacy",
            "scripts": [{"path": "ServerScriptService.DryCase.D1", "className": "ModuleScript",
                         "hash": "00000000", "bytes": 12, "source": "-- v1 dry\nreturn 1\n"}],
        })
        res = self.tool("manage_snapshots", {"action": "restore", "snapshotId": legacy["id"]})
        self.assertTrue(res["ok"], msg=json.dumps(res)[:600])
        self.assertEqual(res["restoredCount"], 1)
        self.assertTrue(res["results"][0]["legacySplit"])
        self.assertEqual((res["results"][0]["parent"], res["results"][0]["name"]),
                         ("ServerScriptService.DryCase", "D1"))
        self.assertTrue(any("predate 6.1.0" in w for w in res["warnings"]), res["warnings"])
        back = self.live_scripts("ServerScriptService.DryCase")["ServerScriptService.DryCase.D1"]
        self.assertNotEqual(back["hash"], v2, "the legacy restore did not write")


# --- v6.1.0 (P3-T5/T6/T7): renderer goldens, kit integrity, operator-script smoke ---

def _scene_part(name, size, pos, color, **props):
    """A Part node in the shape `collect_parts_from_tree` reads."""
    return {"name": name, "className": "Part",
            "properties": {"Size": list(size), "Position": list(pos), "Color": list(color),
                           "Anchored": True, **props},
            "children": []}


def _scene_gui(name, size_px, pos_px, text=None, color=(24, 26, 30), transparency=0.15):
    node = {"name": name, "className": "Frame",
            "properties": {"Size": {"__t": "UDim2", "v": [0, size_px[0], 0, size_px[1]]},
                           "Position": {"__t": "UDim2", "v": [0, pos_px[0], 0, pos_px[1]]},
                           "BackgroundColor3": list(color), "BackgroundTransparency": transparency,
                           "BorderSizePixel": 0},
            "children": []}
    if text is not None:
        node["children"].append({
            "name": f"{name}Label", "className": "TextLabel",
            "properties": {"Size": {"__t": "UDim2", "v": [1, 0, 1, 0]}, "Text": text,
                           "TextColor3": [240, 240, 245], "BackgroundTransparency": 1.0,
                           "TextScaled": True, "Font": "GothamMedium"},
            "children": []})
    return node


def render_golden_scene(name):
    """Fixed scenes for the rasteriser goldens (P3-T5).

    Small on purpose: goldens hash the decoded RGBA buffer byte by byte through the
    repo's own FNV-1a, so 320x200 keeps each scene near-instant while still exercising
    projection, z-ordering, materials, transparency, labels and HUD compositing.
    """
    if name == "single_part":
        return {"workspace_tree": {"name": "Workspace", "className": "Workspace", "children": [
                    _scene_part("Deck", (12, 1, 12), (0, 0, 0), (120, 130, 140))]},
                "width": 320, "height": 200, "include_hud": False,
                "show_labels": False, "show_grid": False}
    if name == "three_part_stack":
        return {"workspace_tree": {"name": "Workspace", "className": "Workspace", "children": [
                    _scene_part("Base", (16, 1, 16), (0, 0, 0), (92, 96, 104)),
                    _scene_part("Mid", (8, 4, 8), (0, 2.5, 0), (168, 74, 58)),
                    _scene_part("Top", (3, 3, 3), (0, 6.5, 0), (226, 196, 96))]},
                "width": 320, "height": 240, "include_hud": False,
                "show_labels": True, "show_grid": True}
    if name == "materials_and_transparency":
        return {"workspace_tree": {"name": "Workspace", "className": "Workspace", "children": [
                    _scene_part("Neon", (4, 4, 4), (-6, 2, 0), (86, 220, 190),
                                Material="Neon"),
                    _scene_part("Glass", (6, 6, 1), (4, 3, -2), (150, 190, 235),
                                Material="Glass", Transparency=0.55),
                    {"name": "Gem", "className": "MeshPart",
                     "properties": {"Size": [3, 5, 3], "Position": [0, 2.5, 4],
                                    "Color": [210, 120, 220], "Anchored": True,
                                    "Material": "ForceField"},
                     "children": []}]},
                "width": 320, "height": 240, "include_hud": False,
                "show_labels": True, "show_grid": False}
    if name == "hud_overlay":
        return {"workspace_tree": {"name": "Workspace", "className": "Workspace", "children": [
                    _scene_part("Deck", (14, 1, 14), (0, 0, 0), (110, 114, 122)),
                    _scene_part("Pillar", (2, 8, 2), (4, 4, -3), (190, 170, 130))]},
                "gui_tree": [_scene_gui("Vitals", (150, 42), (16, 16), text="HP 82"),
                             _scene_gui("Objective", (170, 30), (16, 150),
                                        text="Reach the cabin", transparency=0.35)],
                "width": 320, "height": 240, "include_hud": True,
                "show_labels": False, "show_grid": False}
    if name == "kit_spawn_plaza_with_hud":
        models = HERE.parent / "roblox-kit" / "models"
        world, _ = parse_rbxmx_to_tree(
            (models / "spawn_plaza.rbxmx").read_text(encoding="utf-8"), strip_scripts=True)
        hud, _ = parse_rbxmx_to_tree(
            (models / "hud_modern_shell.rbxmx").read_text(encoding="utf-8"), strip_scripts=True)
        return {"workspace_tree": {"name": "Workspace", "className": "Workspace",
                                   "children": world},
                "gui_tree": hud, "width": 480, "height": 270, "camera_preset": "perspective",
                "explicit_cam_pos": (52, 38, 68), "explicit_look_at": (0, 5, 0),
                "include_hud": True, "show_labels": True, "show_grid": True}
    raise ValueError(f"unknown golden scene {name!r}")


# FNV-1a (mcp_core.fnv1a_hex) over the *decoded RGBA buffer*, not over the PNG: zlib
# output is not guaranteed stable across builds, so hashing compressed bytes would make
# these goldens platform-sensitive for no benefit. Update a hash only when a rendering
# change is deliberate, and regenerate the whole set with:
#   cd roblox-bridge && python3 -B -c "import test_bridge_mcp as t; t.print_renderer_goldens()"
RENDERER_GOLDENS = {
    # name: (fnv1a_hex of the decoded RGBA buffer, width, height)
    "single_part": ("acb6b3ce", 320, 200),
    "three_part_stack": ("303c7fe5", 320, 240),
    "materials_and_transparency": ("2b6796a7", 320, 240),
    "hud_overlay": ("56214d11", 320, 240),
    "kit_spawn_plaza_with_hud": ("2bfb7702", 480, 270),
}


def renderer_golden_hashes():
    out = {}
    for name in ("single_part", "three_part_stack", "materials_and_transparency",
                 "hud_overlay", "kit_spawn_plaza_with_hud"):
        kwargs = render_golden_scene(name)
        png, stats = render_scene_png(**kwargs)
        width, height, rgba = decode_png_rgba(png)
        out[name] = {"hash": fnv1a_hex(rgba), "width": width, "height": height,
                     "stats": stats}
    return out


def print_renderer_goldens():
    """Print the current hashes as a paste-ready dict (see RENDERER_GOLDENS)."""
    for name, info in renderer_golden_hashes().items():
        print(f'    "{name}": ("{info["hash"]}", {info["width"]}, {info["height"]}),')


class TestV61RendererGoldens(unittest.TestCase):
    """P3-T5: `viewport_renderer.render_scene_png` had no direct test at all.

    A rasteriser regression used to be a visual surprise: the offline viewport, the HUD
    compositor and the `spawn_plaza` self-test artifact all render through it, and
    nothing compared their output to anything. These are fixed scenes hashed with the
    repo's own FNV-1a over decoded pixels, so a change in projection, z-order, material
    handling, label placement or HUD compositing is a test failure with the scene named.
    """

    @classmethod
    def setUpClass(cls):
        cls.rendered = renderer_golden_hashes()

    def test_golden_scenes_hash_to_the_committed_values(self):
        self.assertEqual(sorted(RENDERER_GOLDENS), sorted(self.rendered),
                         "RENDERER_GOLDENS and render_golden_scene() list different scenes")
        for name, info in self.rendered.items():
            golden_hash, golden_w, golden_h = RENDERER_GOLDENS[name]
            self.assertEqual((info["width"], info["height"]), (golden_w, golden_h),
                             f"{name}: rendered dimensions changed")
            self.assertEqual(info["hash"], golden_hash,
                             f"{name}: rasteriser output changed. If that was deliberate, "
                             f"regenerate with print_renderer_goldens() and review the diff "
                             f"of the PNG before committing the new hash.")

    def test_rendering_is_deterministic_within_a_run(self):
        kwargs = render_golden_scene("materials_and_transparency")
        first = render_scene_png(**kwargs)[0]
        second = render_scene_png(**kwargs)[0]
        self.assertEqual(first, second, "the same scene rendered different bytes")
        self.assertTrue(first.startswith(b"\x89PNG\r\n\x1a\n"), "not a PNG")

    def test_every_scene_renders_geometry_and_reports_what_it_did(self):
        for name, info in self.rendered.items():
            stats = info["stats"]
            self.assertGreater(stats["partsRendered"], 0, f"{name}: no parts rendered")
            self.assertGreater(stats["facesRasterized"], 0, f"{name}: no faces rasterized")
            self.assertEqual(stats["width"], info["width"], f"{name}: width disagrees")
            self.assertEqual(stats["height"], info["height"], f"{name}: height disagrees")
        self.assertGreater(self.rendered["hud_overlay"]["stats"]["hudElementsComposited"], 0,
                           "the HUD scene composited nothing")
        self.assertGreater(
            self.rendered["kit_spawn_plaza_with_hud"]["stats"]["hudElementsComposited"], 0)

    def test_requested_dimensions_are_clamped_not_trusted(self):
        tiny = render_scene_png(render_golden_scene("single_part")["workspace_tree"],
                                width=1, height=1, include_hud=False)[0]
        huge = render_scene_png(render_golden_scene("single_part")["workspace_tree"],
                                width=99999, height=99999, include_hud=False)[0]
        self.assertEqual(decode_png_rgba(tiny)[:2], (240, 160), "the 240x160 floor moved")
        self.assertEqual(decode_png_rgba(huge)[:2], (1280, 800), "the 1280x800 ceiling moved")

    def test_committed_self_test_viewport_matches_a_fresh_render(self):
        """The tracked artifact is a golden too, and it was stale: it predated the
        renderer's meshPartsRendered/primitivePartsRendered fields and 6.2% of its pixels
        differed from a fresh render. `--check` compares decoded pixels and ignores the
        wall-clock fields, so it cannot pass on a stale image or fail on a faster machine.
        """
        repo = HERE.parent
        script = repo / "tools" / "build_self_test_viewport.py"
        self.assertTrue(script.is_file(), f"{script} is gone; this golden has no generator")
        proc = subprocess.run([sys.executable, "-B", str(script), "--check"],
                              capture_output=True, text=True, timeout=300, cwd=str(repo))
        self.assertEqual(proc.returncode, 0,
                         f"the committed self-test viewport does not match a fresh render:\n"
                         f"{proc.stdout}\n{proc.stderr}")
        self.assertIn("matches a fresh render", proc.stdout)

    def test_rbxmx_round_trips_through_parse_and_serialize(self):
        """P3-T5's other half: `rbxmx_pipeline` had zero references in this file.

        parse -> serialize -> parse must be a fixed point on a real kit model, and the
        tree that comes back must describe the same instances with the same properties.
        """
        models = HERE.parent / "roblox-kit" / "models"
        for model in sorted(models.glob("*.rbxmx"))[:6]:
            original = model.read_text(encoding="utf-8")
            tree, stats = parse_rbxmx_to_tree(original, strip_scripts=True)
            self.assertIsInstance(tree, list, f"{model.name}: parse did not return a tree")
            self.assertGreater(stats.get("itemsParsed", 0), 0, f"{model.name}: parsed nothing")
            xml = serialize_tree_to_rbxmx(tree)
            again, again_stats = parse_rbxmx_to_tree(xml, strip_scripts=True)
            self.assertEqual(again_stats.get("itemsParsed"), stats.get("itemsParsed"),
                             f"{model.name}: round-trip lost instances")
            self.assertEqual(_tree_signature(again), _tree_signature(tree),
                             f"{model.name}: round-trip changed the tree")
            self.assertEqual(serialize_tree_to_rbxmx(again), xml,
                             f"{model.name}: serialize is not idempotent")


def _tree_signature(nodes):
    """Names, classes, child shape and the properties that survive a round trip."""
    out = []
    for node in nodes:
        props = {k: v for k, v in (node.get("properties") or {}).items()
                 if not isinstance(v, (dict, list)) or k in ("Size", "Color")}
        out.append((node.get("name"), node.get("className"),
                    json.dumps(props, sort_keys=True, default=str),
                    _tree_signature(node.get("children") or [])))
    return out


class TestV61KitIntegrity(unittest.TestCase):
    """P3-T6: registry.json, the files on disk, asset-lock.json and modules/Assets.lua
    are four descriptions of one kit, and nothing checked that they agreed.

    This is the CI-visible half of P1-B3: `update_repo_asset_manifest` now writes
    atomically and `image_pipeline.py --check` reports drift, but a registry that lists a
    file which is not there - or an Assets.lua URI that resolves to nothing - is a kit
    that fails at spawn time in Studio, not at build time here. `tools/verify_licences.py`
    does the exhaustive hash and licence pass; this test does the *relationship* pass and
    a deterministic hash sample, so it stays fast enough for `--unit`.
    """

    @classmethod
    def setUpClass(cls):
        cls.kit = HERE.parent / "roblox-kit"
        cls.registry = json.loads(
            (cls.kit / "assets" / "registry.json").read_text(encoding="utf-8"))
        cls.rows = cls.registry["assets"]
        cls.lock = json.loads(
            (cls.kit / "assets" / "asset-lock.json").read_text(encoding="utf-8"))
        cls.assets_lua = (cls.kit / "modules" / "Assets.lua").read_text(encoding="utf-8")

    def test_registry_rows_are_complete_and_their_files_exist(self):
        self.assertEqual(self.registry["schemaVersion"], 1)
        required = {"path", "name", "assetType", "sha256", "bytes", "license",
                    "provenance", "category", "thumbnail"}
        seen = set()
        for row in self.rows:
            missing = required - set(row)
            self.assertFalse(missing, f"{row.get('path')}: missing {sorted(missing)}")
            self.assertRegex(row["sha256"], r"^[0-9a-f]{64}$", f"{row['path']}: short sha256")
            self.assertIn(row["assetType"], {"image", "audio", "model", "sky"})
            self.assertTrue(row["license"], f"{row['path']}: no licence")
            self.assertNotIn(row["path"], seen, f"{row['path']}: registered twice")
            seen.add(row["path"])
            self.assertTrue((HERE.parent / row["path"]).is_file(),
                            f"{row['path']}: registered but not on disk")

    def test_asset_type_counts_are_the_6_1_0_kit(self):
        counts = {}
        for row in self.rows:
            counts[row["assetType"]] = counts.get(row["assetType"], 0) + 1
        # Golden on purpose: an asset that goes missing should fail here, not silently
        # shrink the kit. Update deliberately, with the reason in the commit message.
        self.assertEqual(counts, {"image": 3705, "model": 520, "sky": 50, "audio": 45})
        self.assertEqual(len(self.rows), 4320)
        glb = [r for r in self.rows if r["path"].endswith(".glb")]
        rbxmx = [r for r in self.rows if r["path"].endswith(".rbxmx")]
        self.assertEqual((len(glb), len(rbxmx)), (500, 20))
        on_disk = sorted(p.name for p in (self.kit / "models").glob("*.rbxmx"))
        self.assertEqual(on_disk, sorted(Path(r["path"]).name for r in rbxmx),
                         "models/*.rbxmx and the registry list different files")

    def test_asset_lock_and_registry_describe_the_same_files(self):
        by_path = {r["path"]: r for r in self.rows}
        images = [r for r in self.rows if r["assetType"] in ("image", "sky")]
        audio = [r for r in self.rows if r["assetType"] == "audio"]
        # The lock's "images" bucket covers registered images *and* skies.
        self.assertEqual(len(self.lock["images"]), len(images))
        self.assertEqual(len(self.lock["audio"]), len(audio))
        self.assertEqual(len({v["key"] for v in self.lock["images"].values()}),
                         len(self.lock["images"]), "duplicate image keys in asset-lock.json")
        # The two buckets prefix differently, and Assets.lua's URIs follow the same
        # asymmetry: an image URI is arena_assets/<relPath> (images/ is implied) while an
        # audio URI is arena_assets/audio/<relPath>. Both resolve on disk, so the test
        # encodes the convention instead of assuming one rule fits both buckets.
        checked = 0
        for bucket, reg_prefix, uri_prefix in (
                ("images", "roblox-kit/assets/images/", "rbxasset://arena_assets/"),
                ("audio", "roblox-kit/assets/audio/", "rbxasset://arena_assets/audio/")):
            for key, entry in self.lock[bucket].items():
                rel = entry["relPath"]
                row = by_path.get(reg_prefix + rel)
                self.assertIsNotNone(row, f"asset-lock {bucket}/{key} -> {reg_prefix + rel} "
                                          f"is not in registry.json")
                self.assertEqual(row["bytes"], entry["bytes"], f"{key}: bytes disagree")
                self.assertTrue(row["sha256"].startswith(entry["sha256"]),
                                f"{key}: the lock's short sha256 is not a prefix of the "
                                f"registry's - they are not the same file")
                self.assertEqual(entry["localUri"], uri_prefix + rel,
                                 f"{key}: localUri does not follow the {bucket} convention")
                checked += 1
        self.assertEqual(checked, 3800)

    def test_assets_lua_uris_resolve_and_match_the_lock(self):
        uris = re.findall(r'"rbxasset://arena_assets/([^"]+)"', self.assets_lua)
        self.assertEqual(len(uris), 3800, "Assets.lua and asset-lock.json disagree in size")
        self.assertEqual(len(set(uris)), len(uris), "Assets.lua repeats a URI")
        lock_uris = {v["localUri"].split("arena_assets/", 1)[1]
                     for v in list(self.lock["images"].values()) + list(self.lock["audio"].values())}
        self.assertEqual(set(uris), lock_uris,
                         "Assets.lua and asset-lock.json list different assets")
        for rel in uris:
            for prefix in ("assets/images/", "assets/"):
                if (self.kit / prefix / rel).is_file():
                    break
            else:
                self.fail(f"rbxasset://arena_assets/{rel} resolves to no file in the kit")
        for section in ("Images", "Audio", "Meta"):
            self.assertIn(f"Assets.{section} = {{", self.assets_lua,
                          f"Assets.lua lost its {section} table")

    def test_no_unregistered_asset_hides_in_the_kit(self):
        """Every asset-shaped file under the registry's roots must be registered.

        Two files are legitimately not assets: the skies' own catalogue and the starter
        place. They are named here so that a *new* unregistered PNG, WAV or GLB fails
        instead of being invisible to `spawn_prefab` and to Studio.
        """
        allowed = {"roblox-kit/assets/images/arena_skies/catalog.json",
                   "roblox-kit/models/StarterPlace.rbxlx"}
        extensions = {".png", ".jpg", ".jpeg", ".wav", ".glb", ".rbxmx"}
        registered = {r["path"] for r in self.rows}
        root = HERE.parent
        unregistered = []
        for base in ("assets/images", "assets/audio", "models"):
            for path in (self.kit / base).rglob("*"):
                if not path.is_file() or path.suffix.lower() not in extensions:
                    continue
                rel = path.relative_to(root).as_posix()
                if rel not in registered and rel not in allowed:
                    unregistered.append(rel)
        self.assertEqual(unregistered, [], "asset files on disk that registry.json does not list")
        # And the allowed exceptions are still the only ones, so `allowed` cannot grow
        # quietly into a dumping ground.
        present = {rel for rel in allowed if (root / rel).is_file()}
        self.assertEqual(present, allowed,
                         "the documented non-asset exceptions changed; update the test")

    def test_prefabs_parse_and_every_required_image_exists_and_is_registered(self):
        registered = {r["path"] for r in self.rows}
        prefabs = sorted((self.kit / "prefabs").glob("*.json"))
        self.assertEqual(len(prefabs), 36, "the prefab count moved; docs/FACTS.md says 36")
        refs = 0
        for prefab in prefabs:
            spec = json.loads(prefab.read_text(encoding="utf-8"))
            # A missing `name` is legal - spawn_prefab falls back to the filename and the
            # kit catalogue lists f.stem - but a *different* name would misreport what was
            # spawned, and six prefabs omit the key entirely.
            self.assertEqual(spec.get("name", prefab.stem), prefab.stem,
                             f"{prefab.name}: its `name` disagrees with its filename")
            self.assertTrue(spec.get("description"), f"{prefab.name}: no description")
            # `spawn_prefab` reads only `defaultParent`; four prefabs used to declare
            # `targetParent` instead, which is not an input key anywhere (mcp_core only
            # *reports* targetParent), so the HUD one silently spawned into Workspace.
            self.assertNotIn("targetParent", spec,
                             f"{prefab.name}: `targetParent` is dead data - rename it to "
                             f"`defaultParent`, which is what spawn_prefab reads")
            self.assertIn(spec.get("defaultParent"),
                          {"Workspace", "StarterGui", "Lighting"},
                          f"{prefab.name}: defaultParent {spec.get('defaultParent')!r} is not "
                          f"a service these prefabs can spawn into")
            self.assertIsInstance(spec.get("tree"), list, f"{prefab.name}: tree is not a list")
            self.assertTrue(spec["tree"], f"{prefab.name}: empty tree")
            for rel in spec.get("requiredImages") or []:
                refs += 1
                path = self.kit / "assets" / "images" / rel
                self.assertTrue(path.is_file(),
                                f"{prefab.name} requires {rel}, which is not in the kit "
                                f"(spawn_prefab skips missing images silently, so this "
                                f"prefab would spawn untextured)")
                self.assertIn(path.relative_to(HERE.parent).as_posix(), registered,
                              f"{prefab.name} requires {rel}, which registry.json does not list")
        self.assertEqual(refs, 30, "the prefab image references moved")

    def test_drop_in_systems_and_modules_are_the_shape_the_docs_claim(self):
        categories = sorted(p.name for p in (self.kit / "systems").iterdir() if p.is_dir())
        self.assertEqual(categories, ["core", "liveops", "mechanics", "monetization", "ui"])
        systems = [(c.name, p.name) for c in (self.kit / "systems").iterdir() if c.is_dir()
                   for p in c.iterdir() if p.is_dir()]
        self.assertEqual(len(systems), 27, "docs/FACTS.md and the README claim 27 systems")
        for category, name in systems:
            luau = list((self.kit / "systems" / category / name).rglob("*.lua"))
            self.assertTrue(luau, f"systems/{category}/{name} has no Luau in it")
        modules = sorted((self.kit / "modules").glob("*.lua"))
        self.assertEqual(len(modules), 35, "docs/FACTS.md and the README claim 35 modules "
                                          "(33 before v6.1.0 added FeatureFlags and Throttle)")
        self.assertEqual(len(list((self.kit / "templates" / "screens").glob("*.lua"))), 6)
        templates = json.loads((self.kit / "templates" / "systems.json").read_text(encoding="utf-8"))
        self.assertTrue(templates.get("version"))
        names = [s["name"] for s in templates["systems"]]
        self.assertEqual(len(names), len(set(names)), "templates/systems.json repeats a name")
        for entry in templates["systems"]:
            for key in ("name", "category", "title", "description"):
                self.assertTrue(entry.get(key), f"templates/systems.json: {key} missing")

    def test_a_deterministic_sample_of_registry_hashes_is_real(self):
        """Spot-check the hashes rather than trusting the registry's own numbers.

        Every 251st row sorted by path, so the sample is stable and covers all four asset
        types; `tools/verify_licences.py` hashes all 4,320 in CI.
        """
        import hashlib
        by_type = {}
        for row in self.rows:
            by_type.setdefault(row["assetType"], []).append(row)
        # Every type gets a slice, so "the sample happened to miss the skies" cannot
        # happen again (it did: 4,320 rows every 251st landed on no sky at all).
        sample = []
        for kind in sorted(by_type):
            rows = sorted(by_type[kind], key=lambda r: r["path"])
            # Six per type whatever the type's size, so a 45-row type is not sampled once.
            sample.extend(rows[::max(1, len(rows) // 6)][:6])
        self.assertEqual({r["assetType"] for r in sample},
                         {"image", "audio", "model", "sky"})
        self.assertGreaterEqual(len(sample), 20)
        kinds = set()
        for row in sample:
            digest = hashlib.sha256()
            with (HERE.parent / row["path"]).open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            self.assertEqual(digest.hexdigest(), row["sha256"],
                             f"{row['path']}: registry sha256 does not match the file")
            self.assertEqual((HERE.parent / row["path"]).stat().st_size, row["bytes"],
                             f"{row['path']}: registry bytes do not match the file")
            kinds.add(row["assetType"])
        self.assertEqual(kinds, {"image", "audio", "model", "sky"},
                         "the hash sample missed an asset type")


class TestV61OperatorScriptSmoke(unittest.TestCase):
    """P3-T7: `jobs/*.py` and `tools/*.py` had no tests at all.

    Three properties, all offline: `--help` must work and must not *do* anything (two
    scripts did the work instead of printing help, and one of them rewrote two tracked kit
    artifacts - asking a script what it does must never be a mutation), nothing may touch
    the network at import time, and a script that needs a dependency it does not have must
    say so instead of raising a traceback.
    """

    @classmethod
    def setUpClass(cls):
        cls.repo = HERE.parent
        cls.scripts = sorted(
            [p.relative_to(cls.repo).as_posix() for d in ("jobs", "tools", "roblox-bridge/tools")
             for p in (cls.repo / d).glob("*.py")])

    def test_the_operator_scripts_are_the_ones_we_expect(self):
        self.assertGreaterEqual(len(self.scripts), 11)
        for expected in ("jobs/live_acceptance.py", "jobs/drill_studio_kill.py",
                         "jobs/measure_tunnel_latency.py", "tools/verify_licences.py",
                         "tools/emit_facts.py", "tools/build_self_test_viewport.py",
                         "tools/fetch_assets.py", "tools/build_skies.py",
                         "roblox-bridge/tools/build_release.py",
                         "roblox-bridge/tools/seed_agent_bus.py",
                         "roblox-bridge/tools/build_handoff_pdfs.py"):
            self.assertIn(expected, self.scripts, f"{expected} is gone or was renamed")

    # What these scripts own, and the only thing this test watches. Scoped on purpose:
    # `self_test` runs a *second concurrent copy* of this whole file as a subprocess, and
    # that copy's tests legitimately rewrite `roblox-kit/assets/asset-lock.json`,
    # `modules/Assets.lua` and the generated images. A repo-wide `git status --porcelain`
    # diff therefore blamed the other process's writes on this test and failed a clean run.
    # Every path below is written only by one of the scripts under test, so a change here
    # really is `--help` doing the work.
    OWNED_FILES = (
        "docs/FACTS.md",                              # tools/emit_facts.py
        "roblox-kit/assets/registry.json",            # tools/fetch_assets.py
        "roblox-kit/assets/screenshots/self-test-viewport.png",   # build_self_test_viewport
        "roblox-kit/assets/screenshots/self-test-viewport.json",  # build_self_test_viewport
    )
    OWNED_DIRS = (
        "docs",                                       # + handoff PDFs land one level up
        "handoff",                                    # roblox-bridge/tools/build_handoff_pdfs.py
        "roblox-kit/assets/screenshots",
        "roblox-kit/assets/images/arena_skies",       # tools/build_skies.py
    )

    def _owned_snapshot(self):
        import hashlib
        files = {}
        for rel in self.OWNED_FILES:
            path = self.repo / rel
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        dirs = {}
        for rel in self.OWNED_DIRS:
            root = self.repo / rel
            dirs[rel] = (sorted((p.relative_to(root).as_posix(), p.stat().st_size)
                                for p in root.rglob("*") if p.is_file())
                         if root.is_dir() else None)
        return files, dirs

    def test_help_works_and_writes_nothing(self):
        before_files, before_dirs = self._owned_snapshot()
        reportlab = _module_available("reportlab")
        for script in self.scripts:
            proc = subprocess.run([sys.executable, "-B", script, "--help"],
                                  capture_output=True, text=True, timeout=300, cwd=str(self.repo))
            if script.endswith("build_handoff_pdfs.py") and not reportlab:
                # Its dependency probe is at import time, so --help cannot reach argparse.
                # That is acceptable *because* it says what is missing and how to install
                # it, and does not dump a traceback on the operator.
                self.assertEqual(proc.returncode, 1, f"{script} --help: {proc.stdout}")
                self.assertIn("missing PDF dependency", proc.stderr + proc.stdout)
                self.assertIn("pip install", proc.stderr + proc.stdout)
                self.assertNotIn("Traceback", proc.stderr + proc.stdout)
                continue
            self.assertEqual(proc.returncode, 0,
                             f"{script} --help exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("usage:", proc.stdout, f"{script} --help printed no usage")
            self.assertNotIn("Traceback", proc.stderr, f"{script} --help raised")
            # A script that did its work announces it ("wrote docs/FACTS.md (21 facts)").
            # Cheap second oracle: help text does not start a line with a write verb.
            said = proc.stdout + proc.stderr
            self.assertNotRegex(said, r"(?im)^\s*(wrote|written|regenerated)\b",
                                f"{script} --help announced a write")
        after_files, after_dirs = self._owned_snapshot()
        self.assertEqual(before_files, after_files,
                         "asking a script for --help rewrote a file it owns:\n"
                         f"{_diff_lines(str(before_files), str(after_files))}")
        self.assertEqual(before_dirs, after_dirs,
                         "asking a script for --help added, removed or resized a file it owns:\n"
                         f"{_diff_lines(str(before_dirs), str(after_dirs))}")

    def test_nothing_reaches_the_network_on_import(self):
        probe = (
            "import socket, sys, runpy, urllib.request\n"
            "class NetworkAtImport(AssertionError): pass\n"
            "def deny(*a, **k):\n"
            "    raise NetworkAtImport('network access while importing ' + sys.argv[1])\n"
            "socket.socket = deny\n"
            "socket.create_connection = deny\n"
            "socket.getaddrinfo = deny\n"
            "socket.gethostbyname = deny\n"
            "urllib.request.urlopen = deny\n"
            "try:\n"
            "    runpy.run_path(sys.argv[1], run_name='arena_import_probe')\n"
            "except SystemExit as exc:\n"
            "    print('SYSTEM_EXIT', exc.code)\n"
            "except NetworkAtImport as exc:\n"
            "    print('NETWORK', exc)\n"
            "    sys.exit(3)\n"
        )
        for script in self.scripts:
            proc = subprocess.run([sys.executable, "-B", "-c", probe, script],
                                  capture_output=True, text=True, timeout=300, cwd=str(self.repo))
            self.assertNotEqual(proc.returncode, 3,
                                f"{script} touches the network at import time: {proc.stdout}")
            self.assertNotIn("NETWORK", proc.stdout, f"{script}: {proc.stdout}")
            self.assertNotIn("Traceback", proc.stderr,
                             f"{script} failed to import cleanly:\n{proc.stderr[-800:]}")

    def test_jobs_say_what_they_need_instead_of_guessing(self):
        """Without a bridge URL a job must fail loudly, not default into a live call."""
        for script in ("jobs/live_acceptance.py", "jobs/drill_studio_kill.py",
                       "jobs/measure_tunnel_latency.py"):
            proc = subprocess.run([sys.executable, "-B", script, "--url",
                                   # The token is built by concatenation on purpose: a
                                   # literal `arb_` + 40 characters in a tracked file is
                                   # exactly what tools/check_secrets.sh fails on.
                                   "http://127.0.0.1:1", "--token", "arb_" + "0" * 40],
                                  capture_output=True, text=True, timeout=300, cwd=str(self.repo))
            self.assertNotEqual(proc.returncode, 0,
                                f"{script} reported success against a dead bridge")
            self.assertNotIn("Traceback", proc.stderr,
                             f"{script} crashed instead of reporting:\n{proc.stderr[-800:]}")
            combined = proc.stdout + proc.stderr
            self.assertTrue(combined.strip(), f"{script} failed silently")


def _module_available(name):
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _diff_lines(before, after):
    return "\n".join(f"  + {line}" for line in after.splitlines()
                     if line not in before.splitlines()) or "  (nothing new; a change reverted)"

# Classes that bind a real port and drive the bridge over HTTP. Measured with
# --fast on Python 3.11: these 7 hold ~65 s of the ~71 s (TestV61SecurityHardening
# 31.5 s / TestV5OpsPlatform 22.8 s / TestV55DiscoveryTunnelAndSecurity 10.4 s and
# four under 3 s); every other class together runs in ~2 s, most of it the eleven
# operator-script `--help` subprocesses in TestV61OperatorScriptSmoke. `--unit` runs only
# the others, for iterating on pure helpers. A new HTTP class that is not listed here only
# makes --unit slower - it cannot make a run wrong, and CI always runs everything.
def _write_synthetic_kit(owner: Path) -> Path:
    """A four-asset kit carrying all four self-descriptions, at `owner/roblox-kit`.

    `audit_kit_integrity_report` resolves registry rows against `kit.parent`, so the
    synthetic kit has to sit one level down exactly like the real one does. Deliberately
    tiny: the point of these cases is which counter a mutation moves, not scale.
    """
    kit = owner / "roblox-kit"
    bodies = {
        "assets/images/a.png": b"synthetic-png-a",
        "assets/images/sky/b.png": b"synthetic-png-b",
        "assets/audio/c.wav": b"synthetic-wav-c",
        "models/d.glb": b"synthetic-glb-d",
    }
    kinds = {"a.png": "image", "b.png": "sky", "c.wav": "audio", "d.glb": "model"}
    rows = []
    for rel, body in bodies.items():
        target = kit / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        rows.append({
            "path": f"roblox-kit/{rel}",
            "name": Path(rel).stem,
            "assetType": kinds[Path(rel).name],
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "license": "CC0",
            "provenance": "synthetic-test-kit",
            "category": "test",
            "thumbnail": None,
        })
    (kit / "assets").mkdir(parents=True, exist_ok=True)
    (kit / "assets" / "registry.json").write_text(
        json.dumps({"schemaVersion": 1, "assets": rows}, indent=2), encoding="utf-8")

    lock = {"version": 1, "images": {}, "audio": {}}
    for rel, body in bodies.items():
        if rel.startswith("assets/images/"):
            bucket, rel_path, prefix = "images", rel[len("assets/images/"):], "rbxasset://arena_assets/"
        elif rel.startswith("assets/audio/"):
            bucket, rel_path, prefix = "audio", rel[len("assets/audio/"):], "rbxasset://arena_assets/audio/"
        else:
            continue  # models are not lock entries in the real kit either
        key = Path(rel).stem
        lock[bucket][key] = {
            "key": key, "relPath": rel_path, "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()[:16],
            "localUri": prefix + rel_path, "cloudUri": None,
        }
    (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock, indent=2), encoding="utf-8")

    lua = ["local Assets = {}", ""]
    for section in ("Images", "Audio"):
        lua.append(f"Assets.{section} = {{")
        for key, entry in lock[section.lower()].items():
            lua.append(f'\t{key} = "{entry["localUri"]}",')
        lua.append("}")
    lua.append("Assets.Meta = {")
    for key, entry in lock["images"].items():
        lua.append(f'\t{key} = {{ relPath = "{entry["relPath"]}" }},')
    lua.append("}")
    lua.append("return Assets")
    (kit / "modules").mkdir(parents=True, exist_ok=True)
    (kit / "modules" / "Assets.lua").write_text("\n".join(lua) + "\n", encoding="utf-8")
    return kit


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class TestV61KitIntegrityAuditTool(unittest.TestCase):
    """P5-M1 — `audit_kit_integrity`, and the report function behind it.

    The kit describes itself four times over (registry.json, the files on disk,
    asset-lock.json, modules/Assets.lua) and P3-T6 added a test that the four agree. This
    puts the *same function* behind an agent-facing tool, so an agent asking "is the kit
    intact?" and `make ci` asking it cannot drift apart: one implementation, two callers.

    Every sabotage case below is asserted against the counter it must move, because a
    cross-check that returns `ok: false` for the wrong reason is not a cross-check.
    """

    @classmethod
    def setUpClass(cls):
        # Read-only and offline: no peer, no Studio, no writes.
        cls.report = audit_kit_integrity_report()

    def test_the_real_kit_reports_clean(self):
        r = self.report
        self.assertTrue(r["ok"], json.dumps({"errors": r["errors"], "rowProblems": r["rowProblems"],
                                             "lockDrift": r["lockDrift"],
                                             "assetsLuaDrift": r["assetsLuaDrift"],
                                             "missingFromDisk": r["missingFromDisk"],
                                             "unregisteredOnDisk": r["unregisteredOnDisk"]})[:900])
        self.assertEqual(r["errors"], [])
        for key in ("missingFromDiskTotal", "unregisteredOnDiskTotal", "rowProblemsTotal",
                    "lockDriftTotal", "assetsLuaDriftTotal", "manifestDriftTotal",
                    "hashMismatchesTotal"):
            self.assertEqual(r[key], 0, key)
        self.assertTrue(r["manifestChecked"])
        self.assertEqual(r["checked"]["registryRows"], 4320)
        self.assertEqual(r["checked"]["assetFilesOnDisk"], 4320)
        self.assertEqual(r["checked"]["lockEntries"], 3800)
        self.assertEqual(r["checked"]["assetsLuaUris"], 3800)
        self.assertEqual(r["checked"]["manifestCount"], 3755)
        self.assertEqual(r["checked"]["manifestAudioCount"], 45)
        # Same goldens as TestV61KitIntegrity, reached through the tool's own function.
        self.assertEqual({k: r["counts"][k] for k in ("image", "model", "sky", "audio")},
                         {"image": 3705, "model": 520, "sky": 50, "audio": 45})

    def test_the_sampled_hash_leg_actually_hashes(self):
        # Off by default, so this is the only test that the hashing branch runs at all.
        # `import hashlib` was once missing from mcp_core and the clean run still passed.
        r = audit_kit_integrity_report(verify_hashes=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["checked"]["hashesChecked"], 16)   # 4 picks x 4 assetTypes
        self.assertEqual(r["hashMismatchesTotal"], 0)

    def test_tool_surface_matches_the_function(self):
        via_tool = execute_tool(None, "audit_kit_integrity", {"limit": 3})
        self.assertTrue(via_tool["ok"])
        self.assertEqual(via_tool["checked"]["registryRows"], self.report["checked"]["registryRows"])
        self.assertEqual(via_tool["checked"]["lockEntries"], self.report["checked"]["lockEntries"])
        # A limit clips the *lists*, never the totals: a caller must not read a short list
        # as "few findings".
        self.assertEqual(via_tool["missingFromDiskTotal"], self.report["missingFromDiskTotal"])

    def test_hostile_kit_roots_are_refused(self):
        for bad in ("/etc", "../../etc", "~", "roblox-kit/../../.."):
            with self.subTest(kitRoot=bad):
                with self.assertRaises(UnsafePathError):
                    execute_tool(None, "audit_kit_integrity", {"kitRoot": bad})

    def test_a_kit_root_outside_the_default_skips_only_the_manifest_leg(self):
        tmp = Path(tempfile.mkdtemp(prefix="arena-kit-self-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        kit = _write_synthetic_kit(tmp)
        r = audit_kit_integrity_report(kit_root=str(kit))
        self.assertTrue(r["ok"], json.dumps(r["errors"]) + json.dumps(r["lockDrift"])[:400])
        # The manifest check always reads the repository's own kit, so for any other root it
        # must say it was skipped - not silently report manifestChecked false, which would
        # read as a failure, and not quietly run against the wrong directory.
        self.assertFalse(r["manifestChecked"])
        self.assertIn("skipped", r["checked"]["manifest"])
        self.assertEqual(r["checked"]["registryRows"], 4)
        self.assertEqual(r["counts"]["image"], 1)

    def test_sabotaged_kits_fire_the_counter_they_should(self):
        def mutate_deleted_file(kit):
            (kit / "assets" / "images" / "a.png").unlink()
            return "missingFromDiskTotal"

        def mutate_stray_file(kit):
            (kit / "assets" / "images" / "stray.png").write_bytes(b"not registered")
            return "unregisteredOnDiskTotal"

        def mutate_lock_bytes(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            lock["images"]["a"]["bytes"] += 1
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_lock_sha(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            lock["images"]["a"]["sha256"] = "0" * 16
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_lock_uri(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            lock["images"]["a"]["localUri"] = "rbxasset://arena_assets/wrong/a.png"
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_lock_orphan(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            lock["images"]["ghost"] = dict(lock["images"]["a"], key="ghost", relPath="ghost.png")
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_lock_count(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            del lock["audio"]["c"]
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_lock_duplicate_relpath(kit):
            lock = _read_json(kit / "assets" / "asset-lock.json")
            lock["images"]["aCopy"] = dict(lock["images"]["a"], key="aCopy")
            (kit / "assets" / "asset-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            return "lockDriftTotal"

        def mutate_registry_missing_field(kit):
            reg = _read_json(kit / "assets" / "registry.json")
            del reg["assets"][0]["license"]
            (kit / "assets" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
            return "rowProblemsTotal"

        def mutate_registry_short_sha(kit):
            reg = _read_json(kit / "assets" / "registry.json")
            reg["assets"][0]["sha256"] = "abc123"
            (kit / "assets" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
            return "rowProblemsTotal"

        def mutate_registry_duplicate_row(kit):
            reg = _read_json(kit / "assets" / "registry.json")
            reg["assets"].append(dict(reg["assets"][0]))
            (kit / "assets" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
            return "rowProblemsTotal"

        def mutate_lua_dropped_uri(kit):
            lua = (kit / "modules" / "Assets.lua").read_text(encoding="utf-8")
            (kit / "modules" / "Assets.lua").write_text(
                lua.replace('\ta = "rbxasset://arena_assets/a.png",\n', ""), encoding="utf-8")
            return "assetsLuaDriftTotal"

        def mutate_lua_invented_uri(kit):
            lua = (kit / "modules" / "Assets.lua").read_text(encoding="utf-8")
            (kit / "modules" / "Assets.lua").write_text(
                lua.replace("Assets.Meta = {",
                            'Assets.Meta = {\n\tghost = "rbxasset://arena_assets/ghost.png",'),
                encoding="utf-8")
            return "assetsLuaDriftTotal"

        def mutate_lua_lost_section(kit):
            lua = (kit / "modules" / "Assets.lua").read_text(encoding="utf-8")
            (kit / "modules" / "Assets.lua").write_text(lua.replace("Assets.Meta = {", "Meta = {"),
                                                        encoding="utf-8")
            return "assetsLuaDriftTotal"

        def mutate_tampered_content(kit):
            (kit / "assets" / "images" / "a.png").write_bytes(b"same size, different bytes!")
            return "hashMismatchesTotal"

        def mutate_unreadable_registry(kit):
            (kit / "assets" / "registry.json").write_text("{ not json", encoding="utf-8")
            return "errors"

        def mutate_missing_modules(kit):
            shutil.rmtree(kit / "modules")
            return "errors"

        cases = [
            mutate_deleted_file, mutate_stray_file, mutate_lock_bytes, mutate_lock_sha,
            mutate_lock_uri, mutate_lock_orphan, mutate_lock_count,
            mutate_lock_duplicate_relpath, mutate_registry_missing_field,
            mutate_registry_short_sha, mutate_registry_duplicate_row, mutate_lua_dropped_uri,
            mutate_lua_invented_uri, mutate_lua_lost_section, mutate_tampered_content,
            mutate_unreadable_registry, mutate_missing_modules,
        ]
        for case in cases:
            tmp = Path(tempfile.mkdtemp(prefix="arena-kit-sabotage-"))
            self.addCleanup(shutil.rmtree, tmp, True)
            kit = _write_synthetic_kit(tmp)
            counter = case(kit)
            with self.subTest(sabotage=case.__name__):
                r = audit_kit_integrity_report(kit_root=str(kit), verify_hashes=True)
                self.assertFalse(r["ok"], f"{case.__name__} reported a clean kit")
                # `errors` is a list of strings, everything else a Total counter.
                value = r[counter] if counter != "errors" else len(r[counter])
                self.assertGreater(value, 0, f"{case.__name__} left {counter} empty")

    def test_a_kit_root_that_is_not_a_directory_is_an_error_not_a_crash(self):
        tmp = Path(tempfile.mkdtemp(prefix="arena-kit-notdir-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        r = audit_kit_integrity_report(kit_root=str(tmp / "nope"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("not a directory" in e for e in r["errors"]), r["errors"])

    def test_limit_clips_the_lists_but_never_the_totals(self):
        tmp = Path(tempfile.mkdtemp(prefix="arena-kit-limit-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        kit = _write_synthetic_kit(tmp)
        for rel in ("x1.png", "x2.png", "x3.png"):
            (kit / "assets" / "images" / rel).write_bytes(b"stray")
        clipped = audit_kit_integrity_report(kit_root=str(kit), limit=1)
        full = audit_kit_integrity_report(kit_root=str(kit), limit=100)
        self.assertEqual(len(clipped["unregisteredOnDisk"]), 1)
        self.assertEqual(clipped["unregisteredOnDiskTotal"], 3)
        self.assertEqual(full["unregisteredOnDiskTotal"], 3)
        self.assertEqual(len(full["unregisteredOnDisk"]), 3)


class TestV61AssetReferences(unittest.TestCase):
    """P5-M1 — `audit_asset_references`: what a place points at versus what the kit ships.

    The kit's 3,800 lock entries all carry `cloudUri: null`, so the kit publishes *no*
    Roblox cloud ids and `rbxassetid://` references cannot be resolved against it. Judging
    them anyway would be thousands of false positives, so the report carries
    `manifestTracksCloudIds` and says so in `note` instead of inventing findings.
    """

    TREE = {
        "name": "Workspace", "className": "Workspace", "path": "Workspace",
        "properties": {"Texture": "rbxasset://arena_assets/kenney_fetched/2d/Flag Pack/AD.png"},
        "attributes": {"IconUri": "rbxasset://arena_assets/deleted_from_kit.png"},
        "children": [{
            "name": "Decal", "className": "Decal", "path": "Workspace.Decal",
            "structuredProperties": {"Texture": {"__t": "Content",
                                                 "v": "rbxasset://arena_assets/nope.png"}},
            "children": [],
        }],
    }
    SCRIPTS = [{
        "path": "ServerScriptService.Loader",
        "source": (
            'local Assets = require(game.ReplicatedStorage.Shared.Assets)\n'
            '-- local old = "rbxasset://arena_assets/deleted_from_kit.png"\n'
            'local flag = "rbxasset://arena_assets/kenney_fetched/2d/Flag Pack/AD.png"\n'
            'local again = "rbxasset://arena_assets/kenney_fetched/2d/Flag Pack/AD.png"\n'
            'local third = "rbxasset://arena_assets/kenney_fetched/2d/Flag Pack/AD.png"\n'
            'local cloud = "rbxassetid://777"\n'
            'return {flag, again, third, cloud}\n'
        ),
    }]

    def report(self, **kw):
        from asset_reference_audit import audit_asset_reference_report
        return audit_asset_reference_report(tree=self.TREE, scripts=self.SCRIPTS, **kw)

    def test_missing_kit_assets_are_found_in_properties_and_scripts(self):
        r = self.report()
        self.assertFalse(r["ok"])
        self.assertEqual(sorted(m["uri"] for m in r["missingKitAssets"]),
                         ["rbxasset://arena_assets/deleted_from_kit.png",
                          "rbxasset://arena_assets/nope.png"])
        self.assertEqual(r["missingKitAssetsTotal"], 2)
        # A URI whose path contains spaces is one reference, not three truncated ones. This
        # was a real false positive: kit paths legitimately contain spaces, and a
        # whitespace-delimited scan reported "kenney_fetched/2d/Flag" as a missing asset.
        self.assertEqual({d["value"] for d in r["duplicateReferences"]},
                         {"kenney_fetched/2d/Flag Pack/AD.png"})
        for missing in r["missingKitAssets"]:
            self.assertNotIn("Flag", missing["uri"])

    def test_a_reference_repeated_three_times_is_one_duplicate_finding(self):
        r = self.report()
        dupes = {d["value"]: d for d in r["duplicateReferences"]}
        self.assertEqual(r["duplicateReferencesTotal"], len(r["duplicateReferences"]))
        dupe = dupes["kenney_fetched/2d/Flag Pack/AD.png"]
        # One property plus three script lines. Collapsing the three lines into one - which
        # the dedup used to do, because its key ignored line numbers - reported count 2 and
        # hid two of the three places an agent would have to edit.
        self.assertEqual(dupe["count"], 4)
        self.assertEqual(dupe["where"], ["Workspace.Texture",
                                         "ServerScriptService.Loader:3",
                                         "ServerScriptService.Loader:4",
                                         "ServerScriptService.Loader:5"])

    def test_a_commented_out_reference_is_tagged_and_never_a_finding(self):
        r = self.report()
        self.assertEqual(r["scanned"]["commentedReferences"], 1)
        self.assertEqual(len(r["commentedReferences"]), 1)
        tagged = r["commentedReferences"][0]
        self.assertEqual(tagged["line"], 2)
        self.assertEqual(tagged["value"], "deleted_from_kit.png")
        # `deleted_from_kit.png` is missing from the kit, but only the *live* attribute
        # reference to it may be reported; the comment must not add a second location.
        live = [m for m in r["missingKitAssets"] if m["uri"].endswith("deleted_from_kit.png")]
        self.assertEqual(len(live), 1)
        self.assertEqual(r["scanned"]["commentedReferences"], 1)

    def test_cloud_ids_are_reported_but_not_judged_because_the_kit_tracks_none(self):
        r = self.report()
        self.assertFalse(r["manifestTracksCloudIds"])
        self.assertEqual(r["cloudIdsTotal"], 1)
        self.assertEqual(r["cloudIds"][0]["id"], "777")
        self.assertEqual(r["unknownCloudIdsTotal"], 0)
        self.assertEqual(r["conflictingIdsTotal"], 0)
        self.assertIn("cloudUri", r.get("note", ""))

    def test_the_kit_manifest_leg_reads_the_real_lock(self):
        from asset_reference_audit import load_kit_manifest
        manifest = load_kit_manifest()
        self.assertEqual(manifest["errors"], [])
        self.assertEqual(len(manifest["kitUris"]), 3800)
        self.assertEqual(manifest["cloudIds"], set())
        self.assertFalse(manifest["manifestTracksCloudIds"])
        # The URI whose path has spaces must be in the manifest verbatim.
        self.assertIn("kenney_fetched/2d/Flag Pack/AD.png", manifest["kitUris"])

    def test_collect_references_covers_properties_structured_attributes_and_sources(self):
        from asset_reference_audit import collect_references
        refs = collect_references(self.TREE, self.SCRIPTS)
        origins = sorted({ref["origin"] for ref in refs})
        self.assertEqual(origins, ["attributes", "properties", "script", "structuredProperties"])
        kinds = sorted({ref["kind"] for ref in refs})
        self.assertEqual(kinds, ["cloud", "kit"])
        # Every reference carries enough context to be actionable.
        for ref in refs:
            self.assertTrue(ref["where"], ref)
            self.assertIn("comment", ref)

    def test_limit_clips_lists_not_totals(self):
        r = self.report(limit=1)
        self.assertLessEqual(len(r["missingKitAssets"]), 1)
        self.assertEqual(r["missingKitAssetsTotal"], 2)

    def test_tool_surface_runs_offline_from_supplied_tree_and_scripts(self):
        r = execute_tool(None, "audit_asset_references", {"tree": self.TREE, "scripts": self.SCRIPTS})
        self.assertFalse(r["ok"])
        self.assertEqual(r["missingKitAssetsTotal"], 2)
        self.assertFalse(r["scanned"]["liveTree"])
        self.assertFalse(r["scanned"]["liveScripts"])
        self.assertIsNone(r["scanned"]["root"])

    def test_a_clean_place_reports_ok(self):
        tree = {"name": "Workspace", "className": "Workspace", "path": "Workspace",
                "properties": {"Texture": "rbxasset://arena_assets/kenney_fetched/2d/Flag Pack/AD.png"},
                "children": []}
        from asset_reference_audit import audit_asset_reference_report
        r = audit_asset_reference_report(tree=tree, scripts=[])
        self.assertTrue(r["ok"], json.dumps(r["missingKitAssets"]) + json.dumps(r["errors"]))
        self.assertEqual(r["missingKitAssetsTotal"], 0)

    def test_missing_local_license_evidence_warns_and_downgrades_rights_status(self):
        import mcp_core

        real_safe_path = mcp_core.safe_local_path

        def hide_pinned_license(root, relative, **kwargs):
            if relative == "roblox-kit/assets/licenses/kenney-LICENSE.txt":
                raise FileNotFoundError(relative)
            return real_safe_path(root, relative, **kwargs)

        with mock.patch("mcp_core.safe_local_path", side_effect=hide_pinned_license):
            result = execute_tool(None, "search_assets", {
                "query": "coin", "provenance": "content-hash-match", "limit": 1,
            })
        evidence = next(row for row in result["sourceLicenseEvidence"]
                        if row["sourceId"] == "kenney-art")
        self.assertEqual(evidence["status"], "missing_or_unsafe")
        self.assertEqual(evidence["licenseEvidence"]["status"], "missing_or_unsafe")
        self.assertTrue(any("treat rights as unverified" in warning
                            for warning in result["warnings"]))

    def test_pinned_asset_search_to_virtual_stage_export_reuse_trace(self):
        from rbxmx_pipeline import parse_rbxlx_place

        asset_search = execute_tool(None, "search_assets", {
            "query": "coin", "assetType": "image", "license": "CC0-1.0",
            "provenance": "content-hash-match", "limit": 25,
        })
        asset = next(row for row in asset_search["results"]
                     if row["name"] == "coin" and row["upstreamPath"] ==
                     "icons/Game Icons Expansion/Black/1x/coin.png")
        evidence = next(row for row in asset_search["sourceLicenseEvidence"]
                        if row["sourceId"] == "kenney-art")
        self.assertEqual(asset["sourceCommit"], "3694c6879e487c108f55677be7dd2ca75b07cc3b")
        self.assertEqual(asset["license"], "CC0-1.0")
        self.assertEqual(asset["provenance"], "content-hash-match")
        self.assertEqual(evidence["status"], "local_license_hash_match")
        self.assertEqual(evidence["repositoryLicenseMetadata"], "NOASSERTION")
        self.assertIn("source evidence", " ".join(asset_search["warnings"]).casefold())
        self.assertIn("Roblox cloud asset ID", evidence["scope"])

        repo_root = Path(__file__).resolve().parent.parent
        asset_file = repo_root / asset["path"]
        raw_asset = asset_file.read_bytes()
        self.assertEqual(hashlib.sha256(raw_asset).hexdigest(), asset["sha256"])
        git_blob = hashlib.sha1(f"blob {len(raw_asset)}\0".encode("ascii") + raw_asset).hexdigest()
        self.assertEqual(git_blob, asset["upstreamBlobSha1"])
        for evidence_field in ("licenseEvidence", "sourceEvidence"):
            record = evidence[evidence_field]
            if record.get("sha256"):
                self.assertEqual(record["status"], "local_hash_match", record)

        icon_uri = asset["localStudioUri"]
        staged_services = {
            "Workspace": {"properties": {}, "children": []},
            "StarterGui": {
                "properties": {},
                "children": [{
                    "name": "HUD", "className": "ScreenGui", "children": [{
                        "name": "CoinIcon", "className": "ImageLabel",
                        "properties": {"Image": icon_uri, "BackgroundTransparency": 1},
                    }],
                }],
            },
        }

        import virtual_studio
        with tempfile.TemporaryDirectory(prefix="arena-asset-trace-") as temp:
            with mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": temp}):
                created = virtual_studio.create_stage("Pinned coin icon reuse", services=staged_services)
                inspected = virtual_studio.inspect_stage(
                    created["stageId"], service="StarterGui", include_source=True)
                children = inspected["services"]["StarterGui"]["children"]
                icon = next(node for node in children[0]["children"] if node["name"] == "CoinIcon")
                self.assertEqual(icon["properties"]["Image"], icon_uri)

                audit_tree = {"name": "StarterGui", "className": "StarterGui",
                              "path": "StarterGui", "children": children}
                audit = execute_tool(None, "audit_asset_references", {
                    "tree": audit_tree, "scripts": [],
                })
                self.assertTrue(audit["ok"], json.dumps(audit))
                self.assertEqual(audit["scanned"]["kitReferences"], 1)
                self.assertEqual(audit["missingKitAssetsTotal"], 0)
                self.assertEqual(audit["unresolvedKitFilesTotal"], 0)

                export_path = Path(temp) / "coin-icon-trace.rbxlx"
                exported = virtual_studio.export_stage(created["stageId"], str(export_path))
                self.assertEqual(exported["contentHash"], created["contentHash"])
                exported_services, _stats = parse_rbxlx_place(export_path.read_text(encoding="utf-8"))
                exported_icon = next(
                    node for node in exported_services["StarterGui"]["children"][0]["children"]
                    if node["name"] == "CoinIcon")
                self.assertEqual(exported_icon["properties"]["Image"], icon_uri)


class TestV61RunTestezSuite(unittest.TestCase):
    """P5-M1 — `run_testez_suite`: run a local `tests/` directory inside Studio.

    The repo ships TestEZ-style `*.spec.lua` files and no TestEZ at all, so nothing ever
    executed them. This composes primitives that already exist — build a scratch container,
    hand the runner to `run_studio_tests` (the StudioTestService path, so the session is
    reported and torn down by that machinery), delete the container — rather than adding a
    Studio capability.

    What CI can and cannot prove here is stated plainly: the runner source is checked with
    the repository's own Luau toolchain, the install/run/cleanup plumbing is exercised
    against the mock peer, and the shim's DSL coverage is cross-checked against the specs by
    text. Nothing here executes Luau, so per-spec results stay operator-verify.
    """

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "testez-suite-secret"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-v61-testez-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=cls.port, token=cls.token, state_dir=cls.state_dir)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(
            target=run_mock_loop, args=(cls.base_url, cls.token, cls.stop_mock), daemon=True)
        cls.mock_thread.start()
        for _ in range(80):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)
        cls.client = BridgeClient(base_url=cls.base_url, token=cls.token)

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.state._reaper_stop.set()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.state_dir, ignore_errors=True)

    def tool(self, name: str, args: dict) -> dict:
        return execute_tool(self.client, name, args)

    def children_of(self, path: str) -> list:
        job = self.client.submit_job("inspect", {"path": path, "depth": 1}, wait=25.0, dm="edit")
        payload = job.get("result", job)
        return [c.get("name") for c in (payload.get("children") or [])]

    def test_the_throw_matcher_branches_are_the_documented_truth_table(self):
        """Pin `.to.throw()` semantics, the one matcher that is easy to invert.

        CI has no Luau runtime, so this cannot run the shim: it transliterates the branch
        structure and then asserts the source still has that structure, so editing the Luau
        without re-deriving the table fails here. `expect(f).never.to.throw("x")` means
        "does not throw *that* error", so the message participates in both directions.
        """
        from testez_runner import RUNNER_SOURCE

        def fails(negated: bool, threw: bool, err, wanted) -> bool:
            matched = threw and (wanted is None or wanted in str(err))
            return matched if negated else not matched

        cases = [
            (False, True,  "server-only",   None,     False),  # threw, as asked
            (False, False, None,            None,     True),   # returned, expected a throw
            (False, True,  "server-only",   "server", False),  # message matches
            (False, True,  "other problem", "server", True),   # threw something else
            (False, False, None,            "server", True),   # nothing thrown at all
            (True,  False, None,            None,     False),  # never.throw, returned
            (True,  True,  "server-only",   None,     True),   # never.throw, but threw
            (True,  True,  "other problem", "server", False),  # threw, not that message
            (True,  True,  "server-only",   "server", True),   # threw exactly that
            (True,  False, None,            "server", False),  # nothing thrown
        ]
        for negated, threw, err, wanted, must_fail in cases:
            with self.subTest(negated=negated, threw=threw, wanted=wanted):
                self.assertEqual(fails(negated, threw, err, wanted), must_fail)
        # The coupling: if these lines change, the table above has to be re-derived.
        for fragment in ("local matched = threw and (wanted == nil or string.find(tostring(err), wanted, 1, true) ~= nil)",
                         "if state.negated then\n\t\t\tif matched then",
                         "elseif not matched then"):
            self.assertIn(fragment, RUNNER_SOURCE, fragment[:60])

    def test_the_runner_source_passes_the_repository_luau_toolchain(self):
        from testez_runner import render_runner_source
        res = run_luau_check(code=render_runner_source())["results"][0]
        if not res["toolchainAvailable"]:
            self.skipTest("no Luau toolchain on this host")
        self.assertTrue(res["syntaxOk"], res["compileErrors"])
        self.assertEqual(res["undefinedGlobals"], [])
        self.assertEqual(res["unusedVariables"], [])

    def test_the_bundled_shim_covers_every_construct_the_kit_specs_use(self):
        # The shim is a subset of TestEZ on purpose. The gate is that the subset covers what
        # the repo actually ships: a spec using something else must fail here, not run under
        # a shim that cannot execute it. Every `*.spec.lua` in the repository is in scope -
        # `roblox-kit/modules/tests/` as well as the systems' `tests/` directories - because
        # narrowing the glob is how `FeatureFlags.spec.lua`'s `.to.throw()` was missed once.
        from testez_runner import scan_spec_dsl
        specs = sorted(HERE.parent.rglob("*.spec.lua"))
        self.assertEqual(len(specs), 5, [s.name for s in specs])
        for spec in specs:
            with self.subTest(spec=str(spec.relative_to(HERE.parent))):
                scan = scan_spec_dsl(spec.read_text(encoding="utf-8"))
                self.assertEqual(scan["unsupportedDsl"], [])
                self.assertEqual(scan["unsupportedMatchers"], [])
                self.assertIn("describe", scan["dsl"])
                self.assertIn("expect", scan["dsl"])

    def test_scan_spec_dsl_reports_gaps_and_does_not_invent_them(self):
        from testez_runner import scan_spec_dsl
        cases = [
            ('beforeAll(function() end)', ["beforeAll"], []),
            ('expect(1).to.be.a("number")', [], ["a"]),
            ('expect(x).never.to.be.ok()', [], []),
            # A matcher's *arguments* are field accesses, not matchers. Greedy scanning here
            # once reported SCHEMA/MusicVolume/default as three unsupported matchers.
            ('expect(out.MusicVolume).to.equal(CFG.SCHEMA.MusicVolume.default)', [], []),
            ('local t = { describe = 1 } print(t.describe)', [], []),
            ('expect(a).to.be.near(1.5, 0.01)', [], []),
            ('expect(function() error("x") end).to.throw()', [], []),
            ('expect(f).never.to.throw("server-only")', [], []),
        ]
        for source, want_dsl, want_matchers in cases:
            with self.subTest(source=source):
                scan = scan_spec_dsl(source)
                self.assertEqual(scan["unsupportedDsl"], want_dsl)
                self.assertEqual(scan["unsupportedMatchers"], want_matchers)

    def test_it_installs_runs_and_removes_the_container_again(self):
        before = self.children_of("ServerStorage")
        self.assertNotIn("ArenaTestSuites", before)
        out = self.tool("run_testez_suite",
                        {"testsDir": "roblox-kit/systems/liveops/leaderboard/tests"})
        try:
            self.assertEqual(out["installed"], 1)
            self.assertEqual(out["specs"], ["Leaderboard"])
            self.assertEqual(out["container"], "ServerStorage.ArenaTestSuites")
            self.assertEqual(out["shimGapsTotal"], 0)
            self.assertTrue(out["containerRemoved"])
            self.assertTrue(out["ok"])
            # The session went through run_studio_tests, so it is a StudioTestService run.
            self.assertEqual(out["session"]["mode"], "run")
            self.assertEqual(out["session"]["runner"], out["session"]["runner"])
            self.assertIn("ArenaSpecRunner", json.dumps(out["session"].get("suites")))
        finally:
            self.assertNotIn("ArenaTestSuites", self.children_of("ServerStorage"))

    def test_keep_container_leaves_the_specs_installed_for_follow_up_luau(self):
        out = self.tool("run_testez_suite", {
            "testsDir": "roblox-kit/systems/mechanics/checkpoint-respawn/tests",
            "keepContainer": True})
        try:
            self.assertIn("keepContainer", out["containerRemoved"])
            children = self.children_of("ServerStorage.ArenaTestSuites")
            self.assertIn("CheckpointOrder.spec", children)
            self.assertIn("ArenaSpecRunner", children)
        finally:
            self.client.submit_job("delete", {"paths": ["ServerStorage.ArenaTestSuites"]},
                                   wait=25.0, dm="edit")
        self.assertNotIn("ArenaTestSuites", self.children_of("ServerStorage"))

    def test_a_spec_the_shim_cannot_run_is_reported_not_silently_green(self):
        gap_dir = HERE / "tmp_testez_gap_spec"
        gap_dir.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, gap_dir, True)
        (gap_dir / "Gap.spec.lua").write_text(
            'return function()\n\tbeforeAll(function() end)\n\texpect(1).to.be.a("number")\nend\n',
            encoding="utf-8")
        out = self.tool("run_testez_suite", {"testsDir": "roblox-bridge/tmp_testez_gap_spec"})
        self.assertEqual(out["shimGapsTotal"], 1)
        self.assertEqual(out["shimGaps"][0]["spec"], "Gap.spec")
        self.assertEqual(sorted(out["shimGaps"][0]["unsupported"]), ["a", "beforeAll"])
        self.assertIn("shimGaps", out["note"])
        self.assertTrue(out["containerRemoved"])

    def test_bad_arguments_are_refused_before_anything_is_installed(self):
        cases = [
            ({}, "testsDir is required"),
            ({"testsDir": "/etc/passwd"}, None),                      # UnsafePathError
            ({"testsDir": "../../etc"}, None),                         # UnsafePathError
            ({"testsDir": "roblox-kit/modules"}, "no *.spec.lua"),
            ({"testsDir": "roblox-kit/systems/ui/settings-menu/tests",
              "container": "Bad-Name"}, "dot-separated"),
            ({"testsDir": "roblox-kit/systems/ui/settings-menu/tests",
              "container": "Workspace"}, "inside a service"),
        ]
        for args, fragment in cases:
            with self.subTest(args=args):
                with self.assertRaises((ValueError, UnsafePathError)) as ctx:
                    self.tool("run_testez_suite", args)
                if fragment:
                    self.assertIn(fragment, str(ctx.exception))
        self.assertNotIn("ArenaTestSuites", self.children_of("ServerStorage"))

    def test_max_specs_clamps_toward_the_stricter_bound(self):
        # A nonsense maxSpecs must never install *more* than asked: 0 becomes 1, not the
        # 50-spec default, and 9999 becomes the schema's 200.
        for asked, want in ((0, 1), (1, 1), (9999, 200)):
            with self.subTest(maxSpecs=asked):
                out = self.tool("run_testez_suite", {
                    "testsDir": "roblox-kit/systems/liveops/leaderboard/tests",
                    "maxSpecs": asked})
                self.assertEqual(out["maxSpecs"], want)
        self.assertNotIn("ArenaTestSuites", self.children_of("ServerStorage"))

    def test_the_three_new_tools_are_gated_exactly_as_their_annotations_claim(self):
        from mcp_core import CONFIRM_GATED_TOOLS, is_tool_call_read_only
        # Installing specs writes into the place, so it is confirmation-gated and never
        # read-only. The two audits read files and a tree, so they are the opposite.
        self.assertIn("run_testez_suite", CONFIRM_GATED_TOOLS)
        self.assertFalse(is_tool_call_read_only("run_testez_suite", {}))
        for name in ("audit_kit_integrity", "audit_asset_references"):
            self.assertNotIn(name, CONFIRM_GATED_TOOLS)
            self.assertTrue(is_tool_call_read_only(name, {}))
        specs = {s["name"]: s for s in TOOL_SPECS}
        for name, want_read_only in (("audit_kit_integrity", True),
                                     ("audit_asset_references", True),
                                     ("run_testez_suite", False)):
            ann = specs[name]["annotations"]
            self.assertEqual(ann["readOnlyHint"], want_read_only, name)
            self.assertEqual(ann["destructiveHint"], False, name)
            self.assertEqual(ann["idempotentHint"], True, name)
        self.assertEqual(specs["run_testez_suite"]["inputSchema"]["required"], ["testsDir"])

    def test_a_read_only_inspector_token_sees_the_audits_and_not_the_suite_runner(self):
        # `INSPECTOR_MIXED_TOOLS` is for writers that have a read-only mode. The two audits
        # are annotated read-only and so are visible on their own; `run_testez_suite` writes
        # on every invocation, so a read-only token must neither see it nor be able to call it.
        dispatcher = MCPDispatcher(BridgeClient(read_only=True))
        advertised = {t["name"] for t in dispatcher.visible_tools()}
        self.assertIn("audit_kit_integrity", advertised)
        self.assertIn("audit_asset_references", advertised)
        self.assertNotIn("run_testez_suite", advertised)
        self.assertTrue(dispatcher._invoke_tool(
            "run_testez_suite", {"testsDir": "roblox-kit/systems/ui/settings-menu/tests"})["isError"])

    def test_search_tools_read_only_finds_the_audits_but_not_the_suite_runner(self):
        listed = {r["name"] for r in execute_tool(
            BridgeClient(read_only=True), "search_tools", {"query": "audit", "limit": 100})["results"]}
        self.assertIn("audit_kit_integrity", listed)
        self.assertIn("audit_asset_references", listed)
        runner = {r["name"] for r in execute_tool(
            BridgeClient(read_only=True), "search_tools", {"query": "testez", "limit": 100})["results"]}
        self.assertNotIn("run_testez_suite", runner)



class TestV61AssetReferencesLive(unittest.TestCase):
    """P5-M1 — `audit_asset_references` against a live peer.

    The offline tests above supply a tree and a script list; this one walks the whole live
    path — `inspect` for property references, `hash_scripts` to enumerate, batched
    `read_scripts` for sources — because that chain is what an agent actually calls, and a
    payload shape the mock returns differently would pass offline and fail in Studio.
    """

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "asset-refs-live-secret"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-v61-assetrefs-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=cls.port, token=cls.token, state_dir=cls.state_dir)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(
            target=run_mock_loop, args=(cls.base_url, cls.token, cls.stop_mock), daemon=True)
        cls.mock_thread.start()
        for _ in range(80):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)
        cls.client = BridgeClient(base_url=cls.base_url, token=cls.token)

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.state._reaper_stop.set()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.state_dir, ignore_errors=True)

    def tool(self, name: str, args: dict) -> dict:
        return execute_tool(self.client, name, args)

    def test_a_live_scan_reports_which_path_it_took(self):
        out = self.tool("audit_asset_references", {"path": "ServerScriptService"})
        self.assertEqual(out["errors"], [])
        self.assertTrue(out["scanned"]["liveTree"])
        self.assertTrue(out["scanned"]["liveScripts"])
        self.assertEqual(out["scanned"]["root"], "ServerScriptService")
        # The mock place ships two scripts under ServerScriptService; both must be read,
        # which is what proves the hash_scripts -> read_scripts batching works.
        self.assertEqual(out["scanned"]["scriptsSeen"], 2)
        self.assertEqual(out["scanned"]["scriptsRead"], 2)
        self.assertNotIn("scriptsSkipped", out["scanned"])

    def test_a_missing_kit_reference_written_into_the_place_is_found_live(self):
        uri = "rbxasset://arena_assets/never_shipped_by_the_kit.png"
        probe = "ServerScriptService.ArenaRefProbe"
        # `write_script` takes parent + name, not a dotted path: the mock ignores keys it
        # does not know, so passing `path` silently created the default-named ArenaScript.
        self.client.submit_job("write_script", {
            "parent": "ServerScriptService", "name": "ArenaRefProbe",
            "source": f'local icon = "{uri}"\nreturn icon\n',
            "className": "ModuleScript",
        }, note="test-probe", wait=25.0, dm="edit")
        # `wait` matters: a delete that is merely enqueued has not happened when the next
        # test counts scripts, and the count then disagrees by one.
        self.addCleanup(lambda: self.client.submit_job(
            "delete", {"paths": [probe]}, wait=25.0, dm="edit"))
        out = self.tool("audit_asset_references", {"path": "ServerScriptService"})
        self.assertFalse(out["ok"])
        self.assertIn(uri, [m["uri"] for m in out["missingKitAssets"]])
        finding = [m for m in out["missingKitAssets"] if m["uri"] == uri][0]
        # The finding carries its locations: "missing" alone leaves an agent grepping.
        # Format is `path:line` for a script reference, `path.Property` for a property one.
        self.assertEqual(finding["where"], [f"{probe}:1"])
        self.assertEqual(finding["references"], 1)

    def test_max_scripts_bounds_the_payload_and_says_it_skipped_some(self):
        out = self.tool("audit_asset_references",
                        {"path": "ServerScriptService", "maxScripts": 1})
        self.assertEqual(out["scanned"]["scriptsRead"], 1)
        self.assertEqual(out["scanned"]["scriptsSkipped"], 1)

    def test_a_hostile_kit_root_is_refused_before_any_peer_call(self):
        with self.assertRaises(UnsafePathError):
            self.tool("audit_asset_references", {"kitRoot": "/etc"})



class TestV61BridgePolicyReport(unittest.TestCase):
    """P5-M2 — `BridgeState.policy_report()`, the one function behind `mcp://bridge/policy`,
    `GET /api/policy` and the dashboard's policy panel.

    Offline on purpose: the report is computed from state that a test can construct
    directly, so every posture combination is checkable without binding a port. The point of
    the resource is that an operator can read what is *in force* before exposing a bridge —
    which is only worth anything if the risk list is right for the dangerous combinations,
    not just the default one.
    """

    def state(self, token="policy-test-token-0000", require_confirm="off", read_only=False,
              bind_host=None, allowed_origins=None, public_url=None):
        st = BridgeState(token=token, state_dir=tempfile.mkdtemp(prefix="arena-policy-"),
                         require_confirm=require_confirm, read_only=read_only,
                         allowed_origins=allowed_origins if allowed_origins is not None else "")
        self.addCleanup(st._reaper_stop.set)
        if bind_host:
            st.bind_host, st.bind_port = bind_host, 8077
        if public_url:
            st.tunnel.public_url = public_url
            st.tunnel.state = "online"
        return st

    def risks_of(self, report: dict) -> list:
        return [(r["id"], r["severity"]) for r in report["risks"]]

    def test_a_correctly_configured_bridge_reports_ok_with_no_risks(self):
        for mode in ("destructive", "write", "all"):
            with self.subTest(gate=mode):
                r = self.state(require_confirm=mode).policy_report()
                self.assertEqual(r["riskLevel"], "ok", self.risks_of(r))
                self.assertEqual(r["actionableRisks"], 0)
                self.assertEqual(r["risks"], [])
                self.assertFalse(r["exposed"])
                self.assertEqual(r["auth"]["mode"], "scoped")

    def test_open_auth_is_critical_and_says_how_to_fix_it(self):
        r = self.state(token="").policy_report()
        self.assertEqual(r["riskLevel"], "critical")
        self.assertTrue(r["exposed"])
        self.assertEqual(r["risks"][0]["id"], "auth_open")
        self.assertEqual(r["auth"]["mode"], "open")
        self.assertFalse(r["auth"]["credentialConfigured"])
        # A fix instruction that names a flag which does not exist is worse than none.
        self.assertIn("bridge.token", r["risks"][0]["fix"])

    def test_a_public_bind_escalates_when_auth_is_also_open(self):
        scoped = self.state(bind_host="0.0.0.0").policy_report()
        self.assertEqual(scoped["riskLevel"], "high")
        self.assertTrue(scoped["network"]["bind"]["public"])
        self.assertFalse(scoped["network"]["bind"]["loopback"])
        open_too = self.state(token="", bind_host="0.0.0.0").policy_report()
        self.assertEqual(open_too["riskLevel"], "critical")
        self.assertIn("public_bind", [i for i, _ in self.risks_of(open_too)])
        self.assertEqual(dict(self.risks_of(open_too))["public_bind"], "critical")

    def test_a_published_tunnel_without_auth_is_critical(self):
        r = self.state(token="", public_url="https://mcp.example.com").policy_report()
        self.assertTrue(r["exposed"])
        self.assertIn("tunnel_open", [i for i, _ in self.risks_of(r)])
        self.assertEqual(r["tunnel"]["publicUrl"], "https://mcp.example.com")

    def test_an_unrecognised_gate_mode_is_reported_instead_of_falling_back_silently(self):
        # `--require-confirm=always` is not one of GATE_MODES, so ConfirmGate falls back to
        # "off". An operator who typed it believes a human is in the loop and none is: the
        # report compares what was asked for with what is in force.
        for bogus in ("always", "writes", "ON", "yes"):
            with self.subTest(requested=bogus):
                r = self.state(require_confirm=bogus).policy_report()
                self.assertEqual(r["confirmGate"]["mode"], "off")
                self.assertIn("gate_mode_unrecognised", [i for i, _ in self.risks_of(r)])
                self.assertEqual(r["riskLevel"], "critical")
                # BridgeState normalises the requested value (strip + lower) before storing
                # it, so the message quotes the normalised form.
                self.assertIn(bogus.strip().lower(), r["risks"][0]["message"])

    def test_a_wildcard_cors_origin_is_a_finding(self):
        r = self.state(allowed_origins="*").policy_report()
        self.assertIn("cors_wildcard", [i for i, _ in self.risks_of(r)])
        self.assertTrue(r["network"]["cors"]["wildcard"])
        # The safe default is an empty allowlist, which means same-origin - not "no origins".
        safe = self.state().policy_report()
        self.assertEqual(safe["network"]["cors"]["allowlist"], [])
        self.assertIn("same-origin", safe["network"]["cors"]["policy"])

    def test_read_only_mode_is_reported_as_information_not_risk(self):
        r = self.state(read_only=True, require_confirm="write").policy_report()
        self.assertTrue(r["auth"]["readOnly"])
        self.assertEqual(r["riskLevel"], "ok", self.risks_of(r))
        self.assertEqual([i for i, _ in self.risks_of(r)], ["read_only"])
        self.assertEqual(r["actionableRisks"], 0)

    def test_every_destructive_tool_is_inside_the_confirmation_gate(self):
        # The report computes annotation-versus-gate drift so the two cannot diverge
        # silently. `require_fresh` was the live instance: destructiveHint true, its own
        # description says "may need confirmation", and `destructive` mode let it through.
        r = self.state().policy_report()
        self.assertEqual(r["confirmGate"]["destructiveNotGated"], [])
        self.assertIn("require_fresh", r["confirmGate"]["gatedTools"])
        for name in r["confirmGate"]["destructiveTools"]:
            self.assertIn(name, r["confirmGate"]["gatedTools"], name)
        # `run_luau` is a job kind, not a tool, and must not be reported as one.
        self.assertEqual(r["confirmGate"]["gatedJobKinds"], ["run_luau"])
        self.assertNotIn("run_luau", r["confirmGate"]["gatedTools"])
        tool_names = {spec["name"] for spec in TOOL_SPECS}
        for name in r["confirmGate"]["gatedTools"]:
            self.assertIn(name, tool_names, name)

    def test_tokens_are_counted_by_role_and_never_quoted(self):
        st = self.state()
        reader = st.tokens.create("policy-reader", role="read", rate_limit=10, burst=10)["token"]
        writer = st.tokens.create("policy-writer", role="write", rate_limit=10, burst=10)["token"]
        r = st.policy_report()
        self.assertEqual(r["auth"]["tokens"]["byRole"], {"admin": 1, "read": 1, "write": 1})
        self.assertEqual(r["auth"]["tokens"]["count"], 3)
        self.assertEqual(r["auth"]["tokens"]["active"], 3)
        dumped = json.dumps(r)
        for secret in (reader, writer, st.token):
            self.assertNotIn(secret, dumped)
        # Nor a prefix of one. `TokenRecord.prefix` is `raw[:8]` - the first eight
        # characters of the real secret - and `/api/policy` is a *read-scope* route, while
        # `/api/tokens` (which does show prefixes) is admin-only. So the report aggregates by
        # role and exposes no per-token rows at all; do not "improve" it by adding them.
        self.assertNotIn("prefix", dumped)
        self.assertEqual(sorted(r["auth"]["tokens"]),
                         ["active", "byRole", "count", "expired", "revoked", "roles"])
        self.assertNotIn(reader[:8], dumped)
        self.assertNotIn(writer[:8], dumped)

    def test_a_revoked_and_an_expired_token_are_counted_separately(self):
        st = self.state()
        gone = st.tokens.create("policy-gone", role="read", rate_limit=10, burst=10)
        st.tokens.revoke(gone["id"])
        r = st.policy_report()
        self.assertEqual(r["auth"]["tokens"]["revoked"], 1)
        self.assertEqual(r["auth"]["tokens"]["active"], 1)

    def test_the_report_describes_the_surface_it_is_part_of(self):
        r = self.state().policy_report()
        self.assertEqual(r["surface"]["mcpTools"], len(TOOL_SPECS))
        self.assertEqual(r["surface"]["mcpResources"], len(RESOURCES))
        self.assertEqual(r["surface"]["mcpResourceTemplates"], len(RESOURCE_TEMPLATES))
        self.assertEqual(r["surface"]["mcpPrompts"], len(PROMPTS))
        self.assertEqual(r["version"], "8.6.5")
        self.assertEqual(r["network"]["maxBodyBytes"], 32 * 1024 * 1024)

    def test_risks_are_ordered_worst_first_and_every_one_carries_a_fix(self):
        st = self.state(token="", bind_host="0.0.0.0", allowed_origins="*", public_url="https://x.example")
        r = st.policy_report()
        order = {"critical": 0, "high": 1, "medium": 2, "review": 3, "info": 4}
        severities = [order[x["severity"]] for x in r["risks"]]
        self.assertEqual(severities, sorted(severities), self.risks_of(r))
        for risk in r["risks"]:
            self.assertTrue(risk["fix"], risk["id"])
            self.assertTrue(risk["message"], risk["id"])
            self.assertEqual(set(risk), {"id", "severity", "message", "fix"})


class TestV61PolicyAndKitResources(unittest.TestCase):
    """P5-M2 — the two new resources over the wire: `mcp://kit/integrity` and
    `mcp://bridge/policy`.

    Live because the claims worth testing are transport claims: the policy resource needs a
    read-scoped credential and refuses an anonymous one, the three surfaces that read
    `policy_report()` agree with each other, and the kit report's cache actually caches
    without pretending the payload is fresh.
    """

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = "policy-resource-secret"
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.state_dir = tempfile.mkdtemp(prefix="arena-v61-policy-")
        cls.httpd, cls.state = create_http_server(
            host="127.0.0.1", port=cls.port, token=cls.token, state_dir=cls.state_dir,
            require_confirm="write")
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.stop_mock = threading.Event()
        cls.mock_thread = threading.Thread(
            target=run_mock_loop, args=(cls.base_url, cls.token, cls.stop_mock), daemon=True)
        cls.mock_thread.start()
        for _ in range(80):
            if cls.state.direct_dispatch("health", {})["studio_connected"]:
                break
            threading.Event().wait(0.05)
        cls.client = BridgeClient(base_url=cls.base_url, token=cls.token)
        cls.read_token = cls.state.tokens.create(
            "policy-reader", role="read", rate_limit=100, burst=100)["token"]

    @classmethod
    def tearDownClass(cls):
        cls.stop_mock.set()
        cls.state._reaper_stop.set()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.state_dir, ignore_errors=True)

    def get(self, path: str, token: str = None):
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, None

    def rpc(self, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.base_url}/mcp", data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def read_resource(self, uri: str) -> dict:
        body = self.rpc({"jsonrpc": "2.0", "id": f"read-{uri}", "method": "resources/read",
                         "params": {"uri": uri}})
        self.assertIn("result", body, json.dumps(body)[:400])
        contents = body["result"]["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["uri"], uri)
        return json.loads(contents[0]["text"])

    def test_the_policy_route_needs_a_credential_and_a_read_scope_is_enough(self):
        self.assertEqual(self.get("/api/policy")[0], 401)
        status, body = self.get("/api/policy", self.read_token)
        self.assertEqual(status, 200)
        self.assertEqual(body["auth"]["mode"], "scoped")
        self.assertEqual(body["confirmGate"]["mode"], "write")
        # The bound socket, not the requested one: create_http_server fills these in.
        self.assertEqual(body["network"]["bind"]["host"], "127.0.0.1")
        self.assertEqual(body["network"]["bind"]["port"], self.port)
        self.assertNotIn(self.token, json.dumps(body))
        self.assertNotIn(self.read_token, json.dumps(body))

    def test_all_three_surfaces_read_the_same_policy_function(self):
        via_rest = self.get("/api/policy", self.token)[1]
        via_resource = self.read_resource("mcp://bridge/policy")
        via_tool = execute_tool(self.client, "bridge_ops", {"action": "policy"})
        via_dispatch = self.state.policy_report()
        for label, payload in (("resource", via_resource), ("bridge_ops", via_tool),
                               ("direct", via_dispatch)):
            with self.subTest(surface=label):
                self.assertEqual(payload["auth"], via_rest["auth"])
                self.assertEqual(payload["confirmGate"]["gatedTools"],
                                 via_rest["confirmGate"]["gatedTools"])
                self.assertEqual(payload["network"]["bind"], via_rest["network"]["bind"])
                self.assertEqual(payload["riskLevel"], via_rest["riskLevel"])
                self.assertEqual([r["id"] for r in payload["risks"]],
                                 [r["id"] for r in via_rest["risks"]])

    def test_bridge_ops_policy_is_a_read_and_stays_ungated(self):
        from mcp_core import is_tool_call_read_only
        self.assertTrue(is_tool_call_read_only("bridge_ops", {"action": "policy"}))
        # This fixture runs --require-confirm=write, so a write action would come back
        # input_required; the policy read must not.
        body = self.rpc({"jsonrpc": "2.0", "id": "ops-policy", "method": "tools/call",
                         "params": {"name": "bridge_ops", "arguments": {"action": "policy"}}})
        self.assertNotEqual(body["result"].get("resultType"), "input_required")
        self.assertEqual(body["result"]["structuredContent"]["auth"]["mode"], "scoped")

    def test_the_kit_integrity_resource_reports_the_real_kit_and_caches(self):
        first = self.read_resource("mcp://kit/integrity")
        self.assertTrue(first["ok"], json.dumps(first["errors"])[:400])
        self.assertEqual(first["checked"]["registryRows"], 4320)
        self.assertEqual(first["checked"]["lockEntries"], 3800)
        self.assertTrue(first["manifestChecked"])
        self.assertEqual(first["cacheSeconds"], 30.0)
        second = self.read_resource("mcp://kit/integrity")
        self.assertTrue(second["cached"], "the second read inside 30 s must come from cache")
        self.assertEqual(second["checked"], first["checked"])
        # A cached payload says how old it is rather than wearing a fresh timestamp.
        self.assertGreaterEqual(second["cacheAgeSeconds"], 0.0)
        self.assertLess(second["cacheAgeSeconds"], 30.0)

    def test_the_cache_expires_and_recomputes(self):
        from mcp_core import kit_integrity_cached_report
        stale = kit_integrity_cached_report(max_age=0.0)
        self.assertFalse(stale["cached"], "max_age=0 must force a recomputation")
        self.assertTrue(stale["report"]["ok"])
        fresh = kit_integrity_cached_report(max_age=0.0)
        self.assertFalse(fresh["cached"])

    def test_the_policy_resource_says_so_when_there_is_no_bridge(self):
        payload = json.loads(read_mcp_resource(None, "mcp://bridge/policy")["contents"][0]["text"])
        self.assertFalse(payload["available"])
        self.assertIn("no bridge connection", payload["reason"])

    def test_prompts_list_advertises_all_ten_including_the_three_new_ones(self):
        listed = self.rpc({"jsonrpc": "2.0", "id": "prompts", "method": "prompts/list",
                           "params": {}})["result"]["prompts"]
        names = [row["name"] for row in listed]
        self.assertEqual(len(names), len(PROMPTS))
        for expected in ("security_review", "kit_integrity_triage", "testez_first_workflow"):
            self.assertIn(expected, names)
            row = next(r for r in listed if r["name"] == expected)
            self.assertTrue(row["description"])

    def test_security_review_renders_the_live_posture_not_the_fallback(self):
        body = self.rpc({"jsonrpc": "2.0", "id": "pr1", "method": "prompts/get",
                         "params": {"name": "security_review", "arguments": {}}})
        text = body["result"]["messages"][0]["content"]["text"]
        self.assertNotIn(POLICY_FALLBACK, text)
        self.assertIn("riskLevel: ok", text)
        self.assertIn(f"bind: 127.0.0.1:{self.port}", text)
        # This fixture runs --require-confirm=write, and the prompt must show the mode in
        # force rather than the default.
        self.assertIn("confirm gate: write covering", text)
        self.assertIn("destructiveHint tools not gated: none", text)

    def test_testez_workflow_renders_the_attached_peer(self):
        body = self.rpc({"jsonrpc": "2.0", "id": "pr2", "method": "prompts/get",
                         "params": {"name": "testez_first_workflow",
                                    "arguments": {"system": "liveops/leaderboard"}}})
        text = body["result"]["messages"][0]["content"]["text"]
        self.assertNotIn(PEER_FALLBACK, text)
        self.assertIn("studio_connected true", text)
        self.assertIn("Specs CAN be executed against this peer with `run_testez_suite`", text)
        # The peer row names the place; a None interpolated here reads like a measurement.
        self.assertNotIn("] None", text)

    def test_prompts_degrade_against_a_dead_bridge_instead_of_raising(self):
        dead = BridgeClient(base_url=f"http://127.0.0.1:{_free_port()}", token=self.token)
        for name, fallback in (("security_review", POLICY_FALLBACK),
                               ("testez_first_workflow", PEER_FALLBACK)):
            with self.subTest(prompt=name):
                text = get_mcp_prompt(name, {}, dead)["messages"][0]["content"]["text"]
                self.assertIn(fallback, text)
        # The kit check needs no bridge at all, so it still renders measured numbers.
        kit = get_mcp_prompt("kit_integrity_triage", {}, dead)["messages"][0]["content"]["text"]
        self.assertIn("registry rows 4320", kit)

    def test_resources_list_advertises_both_and_pagination_still_covers_them(self):
        listed = self.rpc({"jsonrpc": "2.0", "id": "list", "method": "resources/list",
                           "params": {}})["result"]
        uris = [r["uri"] for r in listed["resources"]]
        # v8.5.0: 14 data resources + 2 MCP Apps ui:// views.
        self.assertEqual(len(uris), 16)
        self.assertIn("mcp://kit/integrity", uris)
        self.assertIn("mcp://bridge/policy", uris)
        self.assertIn("ui://arena/viewport.html", uris)
        self.assertIn("ui://arena/workflow.html", uris)
        for row in listed["resources"]:
            if row["uri"] in ("mcp://kit/integrity", "mcp://bridge/policy"):
                self.assertEqual(row["mimeType"], "application/json")
                self.assertTrue(row["name"] and row["description"])
        # The default page size is 50, so an unpaginated client sees all 16; a paginating
        # one must still reach the last page through the cursor.
        page = self.rpc({"jsonrpc": "2.0", "id": "page", "method": "resources/list",
                         "params": {"pageSize": 5}})["result"]
        self.assertEqual(len(page["resources"]), 5)
        cursor = page.get("nextCursor")
        self.assertTrue(cursor)
        seen = {r["uri"] for r in page["resources"]}
        while cursor:
            nxt = self.rpc({"jsonrpc": "2.0", "id": "page", "method": "resources/list",
                            "params": {"pageSize": 5, "cursor": cursor}})["result"]
            seen |= {r["uri"] for r in nxt["resources"]}
            cursor = nxt.get("nextCursor")
        self.assertEqual(seen, set(uris))



class TestV61M3Prompts(unittest.TestCase):
    """P5-M3 — three prompts that render live state and degrade without lying.

    The requirement is not "three more prompts": it is that each one degrades when there is
    no Studio peer *and does not imply it proved anything*. A prompt that renders an empty
    posture section reads to an agent as "nothing wrong here", which is the opposite of the
    truth, so the fallbacks say out loud that nothing was measured.
    """

    def render(self, name: str, args: dict = None, client=None) -> str:
        prompt = get_mcp_prompt(name, args or {}, client)
        text = prompt["messages"][0]["content"]["text"]
        self.assertEqual(prompt["role"] if "role" in prompt else "user", "user")
        self.assertEqual(prompt["messages"][0]["role"], "user")
        spec = next(p for p in PROMPTS if p["name"] == name)
        self.assertEqual(prompt["description"], spec["description"])
        return text

    def test_every_advertised_prompt_renders_without_a_client(self):
        # The invariant that matters: a PROMPTS entry with no branch in `get_mcp_prompt` is a
        # prompt that raises KeyError the moment a client asks for it. Derived, not a literal
        # count, so adding a prompt cannot make this test stale.
        self.assertEqual(len({p["name"] for p in PROMPTS}), len(PROMPTS), "duplicate prompt name")
        for spec in PROMPTS:
            with self.subTest(prompt=spec["name"]):
                text = self.render(spec["name"])
                self.assertTrue(text.strip())
                self.assertTrue(spec["title"] and spec["description"])
                for arg in spec.get("arguments") or []:
                    self.assertIsInstance(arg.get("required"), bool, arg)
                    self.assertTrue(arg.get("description"), arg)

    def test_unknown_prompt_names_are_refused(self):
        with self.assertRaises(KeyError):
            get_mcp_prompt("not_a_prompt", {}, None)

    def test_security_review_degrades_and_says_nothing_was_measured(self):
        text = self.render("security_review")
        self.assertIn("UNAVAILABLE", text)
        self.assertIn("unverified", text)
        # It must not read as a clean report just because the bridge was unreachable.
        self.assertNotIn("riskLevel: ok", text)
        self.assertIn("mcp://bridge/policy", text)
        self.assertIn("/api/audit", text)
        self.assertIn("/api/tokens", text)

    def test_security_review_walks_the_whole_p0_checklist(self):
        text = self.render("security_review")
        for item in ("S1 gate parity", "S2 owner-token disclosure", "S3 dashboard XSS",
                     "S4 path confinement", "S5 safe defaults", "S6 kit source"):
            self.assertIn(item, text)
        # The evidence rule is the point of the prompt.
        self.assertIn("Every claim cites the call that produced it", text)
        self.assertIn("exact command an operator must run", text)
        # And it must not turn into a remediation run, or leak credentials into a report.
        self.assertIn("read-only by intent", text)
        self.assertIn("Never paste a token value, hash or prefix", text)

    def test_security_review_substitutes_its_focus_argument(self):
        self.assertIn("Focus: cors and tunnel exposure",
                      self.render("security_review", {"focus": "cors and tunnel exposure"}))
        self.assertIn("Focus: everything the posture report flags",
                      self.render("security_review"))

    def test_kit_integrity_triage_renders_the_real_report_offline(self):
        # No peer and no bridge: the kit check is pure filesystem, so it must still render
        # measured numbers rather than a fallback.
        text = self.render("kit_integrity_triage")
        self.assertNotIn(KIT_INTEGRITY_FALLBACK, text)
        self.assertIn("registry rows 4320", text)
        self.assertIn("lock entries 3800", text)
        self.assertIn("Assets.lua URIs 3800", text)
        self.assertIn("ok: True", text)
        # Off by default, so the prompt must not let a 0 read as "nothing is wrong".
        self.assertIn("hashes sampled: 0", text)
        self.assertIn("not because nothing is wrong", text)

    def test_kit_integrity_triage_carries_the_repairs_that_cannot_make_things_worse(self):
        text = self.render("kit_integrity_triage")
        # Generated file: regenerate, never hand-edit.
        self.assertIn("GENERATED by `image_pipeline.py`", text)
        self.assertIn("Never hand-edit it", text)
        # Re-serialising a kit JSON with json.dumps explodes inline arrays across the file.
        self.assertIn("Never re-serialise a kit JSON file with `json.dumps`", text)
        # verify_licences failing means a file moved, not that the fetcher is broken.
        self.assertIn("a file MOVED", text)
        # Every finding class gets a repair, and the registry row is never deleted to silence one.
        for finding in ("missingFromDisk", "unregisteredOnDisk", "rowProblems", "lockDrift",
                        "assetsLuaDrift", "manifestDrift", "hashMismatches"):
            self.assertIn(finding, text)
        self.assertIn("Do NOT delete the registry row", text)
        self.assertIn("git checkout --", text)
        self.assertIn("verifyHashes: true", text)

    def test_testez_first_workflow_is_spec_first_and_honest_about_its_limits(self):
        text = self.render("testez_first_workflow")
        self.assertIn(PEER_FALLBACK, text)
        self.assertIn("FIRST", text)
        self.assertIn("run_testez_suite", text)
        # The shim verdict is not a TestEZ verdict, and shimGaps is the silent-green guard.
        self.assertIn("bundled-shim", text)
        self.assertIn("shimGaps", text)
        self.assertIn("check_globals.sh", text)
        # The limits, in the order the handoff demands: what is proved here, what is not.
        self.assertIn("proved here", text)
        self.assertIn("NOT proved here", text)
        self.assertIn("operator-verify", text)
        # TestEZ's `to.equal` is reference equality on tables: the trap is named, not implied.
        self.assertIn("compares table *references*", text)

    def test_testez_first_workflow_substitutes_its_arguments(self):
        text = self.render("testez_first_workflow",
                           {"system": "liveops/leaderboard", "behaviour": "page clamping"})
        self.assertIn("Build `liveops/leaderboard` spec-first", text)
        self.assertIn("Behaviour to pin down: page clamping", text)

    def test_kit_integrity_triage_substitutes_its_kit_root(self):
        self.assertIn("in /tmp/some-other-kit",
                      self.render("kit_integrity_triage", {"kitRoot": "/tmp/some-other-kit"}))



def _skill_files_for_count():
    """Every skill's `SKILL.md`, for pack-wide shape assertions."""
    from mcp_core import _skill_files
    return _skill_files()


class TestV61NewSkills(unittest.TestCase):
    """P5-SK1/SK2 — two skills, and the invariant that every skill keeps its shape.

    A skill is prose that an agent will act on, so the failure mode that matters is a skill
    describing tools, fields or module behaviour that do not exist. The last two tests here
    tie each factual claim to the source that makes it true.
    """

    NEW = ("roblox-observability-and-telemetry", "roblox-save-migration")
    REPO = HERE.parent

    def instructions(self, name: str) -> str:
        return apply_skill_helper(name)["instructions"]

    def test_every_skill_has_its_own_frontmatter(self):
        from mcp_core import _skill_files, _skill_description
        skills = _skill_files()
        self.assertEqual(len(skills), 35)
        self.assertEqual(len({n for n, _ in skills}), 35, "duplicate skill name")
        for name, path in skills:
            with self.subTest(skill=name):
                self.assertEqual(path.name, "SKILL.md")
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("---\n"), "missing frontmatter")
                # `_skill_files()` keys skills by directory, and nothing parses the
                # frontmatter `name:`, so a mismatch is invisible to the tools and still a
                # trap: an agent that reads the frontmatter calls apply_skill with a name
                # that raises KeyError. `roblox-stud-ui-design` shipped that mismatch
                # (`name: stud-ui-clean-roblox`) until this test found it.
                self.assertIn(f"\nname: {name}\n", text, "frontmatter name != directory")
                self.assertTrue(_skill_description(text), "empty description")

    def test_every_skill_ends_with_a_verification_section_that_states_limits(self):
        skills = _skill_files_for_count()
        self.assertEqual(len(skills), 35)
        limit_markers = (
            "cannot", "does not prove", "does not establish", "does not certify",
            "do not prove", "not proof", "not evidence", "never the game", "doesn't prove",
        )
        verified = 0
        for name, path in skills:
            with self.subTest(skill=name):
                text = path.read_text(encoding="utf-8")
                marker = "\n## Verification\n"
                self.assertEqual(text.count(marker), 1, "expected exactly one Verification section")
                self.assertIn(marker, text)
                section = text.split(marker, 1)[1]
                self.assertNotRegex(section, r"(?m)^##(?:\s|$)",
                                    "Verification must be the final level-two section")
                self.assertTrue(section.strip(), "empty Verification section")
                limits = section.casefold()
                self.assertTrue(any(phrase in limits for phrase in limit_markers),
                                "Verification must state what its checks cannot establish")
                verified += 1
        self.assertEqual(verified, len(skills), "every skill must be verified or state its limits")

        # The two newest skills require an explicit operator/unverified handoff as well.
        for name in self.NEW:
            with self.subTest(skill=name):
                limits = self.instructions(name).split("\n## Verification", 1)[1].casefold()
                for phrase in ("unverified", "operator", "cannot"):
                    self.assertIn(phrase, limits)

    def test_the_new_skills_are_found_by_their_topic_words(self):
        for query, expected in (("telemetry", "roblox-observability-and-telemetry"),
                                ("migration", "roblox-save-migration"),
                                ("observability", "roblox-observability-and-telemetry"),
                                ("logging", "roblox-observability-and-telemetry"),
                                ("schema version", "roblox-save-migration"),
                                ("crash reporting", "roblox-observability-and-telemetry")):
            with self.subTest(query=query):
                results = search_skills_helper(query, limit=100)["results"]
                self.assertEqual(results[0]["name"], expected)
                self.assertTrue(results[0]["matchedFields"])
        for query in ("roll back a save format change", "add a field to a live save",
                      "why did studio crash", "memory budget on mobile"):
            with self.subTest(query=query):
                names = [r["name"] for r in search_skills_helper(query, limit=3)["results"]]
                self.assertIn(names[0], self.NEW)

    def test_the_new_skills_do_not_steal_the_existing_top_hits(self):
        # Adding a skill changes every IDF in the index, so the pairs the pack already
        # documents are re-asserted here rather than assumed.
        for query, expected in (("how do I handle a failed datastore load", "roblox-data-reliability"),
                                ("persistence", "roblox-data-reliability"),
                                ("performance profiling", "roblox-performance-profiling"),
                                ("receipts and duplicate purchase rewards", "roblox-monetization")):
            with self.subTest(query=query):
                self.assertEqual(search_skills_helper(query, limit=100)["results"][0]["name"], expected)

    def test_save_migration_pairs_with_data_reliability_instead_of_replacing_it(self):
        for query in ("migrate datastore schema safely", "how do I version player saves"):
            with self.subTest(query=query):
                names = [r["name"] for r in search_skills_helper(query, limit=100)["results"]]
                self.assertEqual(names[0], "roblox-save-migration")
                self.assertIn("roblox-data-reliability", names[:4])
        # And the skill says so itself, rather than leaving a reader to guess the split.
        self.assertIn("roblox-data-reliability", self.instructions("roblox-save-migration"))

    def test_references_are_listed_searchable_and_bounded(self):
        expected = {
            "roblox-observability-and-telemetry": ["references/budgets-and-sampling.md",
                                                   "references/logging-patterns.md"],
            "roblox-save-migration": ["references/datastoresafe-gaps.md",
                                      "references/migration-steps.md"],
        }
        for name, paths in expected.items():
            with self.subTest(skill=name):
                listing = skill_references_helper(name)
                self.assertEqual(sorted(i["path"] for i in listing["items"]), sorted(paths))
                for path in paths:
                    body = skill_references_helper(name, "read", path)["content"]
                    self.assertTrue(body.strip())
        found = search_skills_helper("peer_crash_loop", limit=100, include_references=True)
        self.assertTrue(found["referenceSearch"]["complete"])
        self.assertEqual(found["results"][0]["name"], "roblox-observability-and-telemetry")
        self.assertIn("references/budgets-and-sampling.md",
                      [m["path"] for m in found["results"][0]["matchedReferences"]])
        found = search_skills_helper("missingStep", limit=100, include_references=True)
        self.assertEqual(found["results"][0]["name"], "roblox-save-migration")

    def test_the_observability_skill_describes_the_plugin_that_exists(self):
        plugin = (HERE / "ArenaBridge.lua").read_text(encoding="utf-8")
        bridge = (HERE / "mcp_core.py").read_text(encoding="utf-8")
        text = self.instructions("roblox-observability-and-telemetry")
        # memoryMb / physicsFps come from these two calls, and both are pcall-guarded, which
        # is why the skill insists `nil` means unmeasured rather than zero.
        self.assertIn("GetTotalMemoryUsageMb", plugin)
        self.assertIn("GetRealPhysicsFPS", plugin)
        self.assertIn("memoryMb = okMem", plugin)
        self.assertIn("physicsFps = okFps", plugin)
        self.assertIn("memoryMb", text)
        self.assertIn("physicsFps", text)
        self.assertIn("`nil` means unmeasured, never zero", text)
        # perf_audit's nulls, bounded hierarchy, and descendant-summary coverage are
        # implementation facts, not invented by the skill.
        self.assertIn('"triangleCount": None', bridge)
        self.assertIn('"textureMemoryEstimateMB": None', bridge)
        self.assertIn('"maxChildren": 500', bridge)
        self.assertIn('"descendantSummary": True', bridge)
        self.assertIn("out.totalDescendants = totalDesc", plugin)
        self.assertIn("childrenTruncated", plugin)
        for claim in ("triangleCount: null", "textureMemoryEstimateMB: null",
                      "depth: 20", "maxChildren: 500", "uniqueMeshCount",
                      "coverage.classSummaryComplete", "coverage.hierarchyComplete",
                      "coverage.propertyMetricsComplete", 'mobileVerdict` is `unmeasured'):
            self.assertIn(claim, text)
        # The crash-loop path the skill tells operators to page on.
        server = (HERE / "server.py").read_text(encoding="utf-8")
        for needle in ("peer_crash_loop", "job.crash_loop", "bridge_jobs_crash_loop_total"):
            self.assertIn(needle, server)
            self.assertIn(needle, text)
        # Every tool it names is a registered tool, and the one job kind it names is a real
        # job kind rather than a tool that happens not to exist.
        registered = {spec["name"] for spec in TOOL_SPECS}
        for tool in ("get_console_output", "get_studio_state", "perf_audit", "survey_place",
                     "luau_check", "execute_luau"):
            self.assertIn(tool, text)
            self.assertIn(tool, registered)
        self.assertIn("`run_luau` job", text)
        self.assertNotIn("run_luau", registered)
        state = BridgeState(token="skill-claim-token-000",
                            state_dir=tempfile.mkdtemp(prefix="arena-skill-"),
                            require_confirm="write")
        self.addCleanup(state._reaper_stop.set)
        self.assertEqual(state.policy_report()["confirmGate"]["gatedJobKinds"], ["run_luau"])

    def test_the_migration_skill_describes_the_kit_engine_that_exists(self):
        data_dir = self.REPO / "roblox-kit" / "systems" / "core" / "data"
        engine = (data_dir / "shared" / "SaveMigrations.lua").read_text(encoding="utf-8")
        service = (data_dir / "server" / "DataService.server.lua").read_text(encoding="utf-8")
        config = (data_dir / "shared" / "DataConfig.lua").read_text(encoding="utf-8")
        readme = (data_dir / "README.md").read_text(encoding="utf-8")
        text = self.instructions("roblox-save-migration")
        # The six statuses the skill documents are the six the engine returns.
        self.assertEqual(sorted(re.findall(r'"(\w+)", nil', engine) +
                                re.findall(r'"(\w+)", (?:data|working)', engine)),
                         ["current", "failed", "migrated", "missingStep", "newer", "reset"])
        for status in ("current", "migrated", "reset", "newer", "missingStep", "failed"):
            self.assertIn(f"`{status}`", text)
        # Order is the whole lesson, and the kit's own comment is the evidence for it.
        self.assertIn("migrate before Reconcile, which would fill a missing dataVersion", service)
        self.assertIn("Migrate before reconcile", text)
        # "the input is never modified" is the README's wording for the deep-copy guarantee,
        # and the skill repeats it; the engine's `deepCopy` is what makes it true.
        self.assertIn("the input is never modified", engine)
        self.assertIn("never modifies its input", text)
        self.assertIn("local function deepCopy", engine)
        self.assertIn("Steps run on a deep copy", readme)
        # `newer` is refused without a warn; the skill says that is deliberate.
        self.assertIn('if status ~= "newer" then', service)
        self.assertIn("does **not** `warn` on `newer`", text)
        # The Studio store suffix is why a Studio test never touches production.
        self.assertIn('STUDIO_SUFFIX = "_Studio"', config)
        self.assertIn("DataConfig.STUDIO_SUFFIX", service)
        self.assertIn("PlayerData_Studio", text)
        # And the gap the skill states rather than glosses: the README promises a spec the
        # system does not ship.
        self.assertIn("SaveMigrations.spec.lua", readme)
        self.assertFalse((data_dir / "tests").exists(),
                         "the data system grew a tests/ dir — update the skill's stated gap")
        self.assertIn("ships **no `tests/` directory**", text)



class TestPerformanceSampleComparison(unittest.TestCase):
    """Compare real, caller-supplied runtime samples without invoking Studio."""

    @staticmethod
    def run_record(revision="before", *, metrics=None, **capture_overrides):
        capture = {
            "scenarioId": "match-one-round",
            "target": "client",
            "environment": "physical_device",
            "deviceProfile": "budget-android-4gb",
            "runtimeVersion": "0.700.0",
            "playerCount": 4,
            "graphicsQuality": "level-4",
            "networkProfile": "50ms-10Mbps-1pct-loss",
            "profiler": "Roblox MicroProfiler + Stats",
            "profilerVersion": "0.700.0",
            "sampleIntervalSeconds": 5,
            "warmupSeconds": 30,
            "durationSeconds": 120,
            "placeRevision": revision,
        }
        capture.update(capture_overrides)
        return {
            "schema": "arena-runtime-samples/1",
            "capture": capture,
            "metrics": metrics or {
                "clientFrameMs": {"unit": "ms", "direction": "lower_is_better",
                                  "samples": [10, 11, 12, 13, 14]},
            },
        }

    def test_distribution_comparison_uses_caller_directions_and_threshold(self):
        from mcp_core import execute_tool, is_tool_call_read_only

        baseline = self.run_record(metrics={
            "clientFrameMs": {"unit": "ms", "direction": "lower_is_better",
                              "samples": [10, 11, 12, 13, 14]},
            "memoryMb": {"unit": "MiB", "direction": "lower_is_better",
                         "samples": [100, 110, 120, 130, 140]},
            "physicsFps": {"unit": "fps", "direction": "higher_is_better",
                           "samples": [56, 57, 58, 59, 60]},
        })
        candidate = self.run_record("after-change", metrics={
            "clientFrameMs": {"unit": "ms", "direction": "lower_is_better",
                              "samples": [11, 12, 13, 20, 22]},
            "memoryMb": {"unit": "MiB", "direction": "lower_is_better",
                         "samples": [90, 100, 110, 120, 130]},
            "physicsFps": {"unit": "fps", "direction": "higher_is_better",
                           "samples": [54, 55, 56, 57, 58]},
        })

        self.assertTrue(is_tool_call_read_only("compare_runtime_samples", {}))
        self.assertEqual(execute_tool(None, "search_tools", {"query": "performance"})["results"][0]["name"], "perf_audit")
        self.assertEqual(execute_tool(None, "search_tools", {"query": "runtime profile samples"})["results"][0]["name"], "compare_runtime_samples")
        result = execute_tool(None, "compare_runtime_samples", {
            "baseline": baseline, "candidate": candidate,
            "regressionThresholdPercent": 10,
        })
        self.assertTrue(result["comparable"])
        self.assertEqual(result["baselinePlaceRevision"], "before")
        self.assertEqual(result["candidatePlaceRevision"], "after-change")
        self.assertEqual(result["metricsCompared"], 3)
        metrics = {item["name"]: item for item in result["metrics"]}
        self.assertEqual(metrics["clientFrameMs"]["baseline"]["median"], 12)
        self.assertEqual(metrics["clientFrameMs"]["baseline"]["p95"], 14)
        self.assertEqual(metrics["clientFrameMs"]["candidate"]["median"], 13)
        self.assertEqual(metrics["clientFrameMs"]["thresholdSignal"], "regression_signal")
        self.assertEqual(metrics["memoryMb"]["thresholdSignal"], "within_threshold")
        self.assertEqual(metrics["physicsFps"]["direction"], "higher_is_better")
        self.assertEqual(metrics["physicsFps"]["thresholdSignal"], "within_threshold")
        self.assertEqual(result["summary"]["regressionSignals"], 1)
        self.assertIn("does not capture", result["limitations"][0])

    def test_context_and_metric_mismatches_block_comparison_but_revision_may_change(self):
        from mcp_core import execute_tool

        baseline = self.run_record()
        changed_device = self.run_record("after", deviceProfile="different-device")
        result = execute_tool(None, "compare_runtime_samples", {
            "baseline": baseline, "candidate": changed_device,
        })
        self.assertFalse(result["comparable"])
        self.assertEqual(result["incompatibleFields"], ["deviceProfile"])
        self.assertEqual(result["metrics"], [])

        changed_metric = self.run_record("after", metrics={
            "clientFrameMs": {"unit": "seconds", "direction": "lower_is_better",
                              "samples": [0.01, 0.02, 0.03, 0.04, 0.05]},
        })
        result = execute_tool(None, "compare_runtime_samples", {
            "baseline": baseline, "candidate": changed_metric,
        })
        self.assertFalse(result["comparable"])
        self.assertEqual(result["incompatibleFields"], ["metrics.clientFrameMs.unit"])

        changed_name = self.run_record("after", metrics={
            "serverFrameMs": {"unit": "ms", "direction": "lower_is_better",
                              "samples": [10, 11, 12, 13, 14]},
        })
        result = execute_tool(None, "compare_runtime_samples", {
            "baseline": baseline, "candidate": changed_name,
        })
        self.assertIn("metricNames", result["incompatibleFields"])

    def test_zero_baseline_is_unquantified_and_output_is_strict_json(self):
        import json
        from mcp_core import execute_tool

        baseline = self.run_record(metrics={
            "errorCount": {"unit": "events", "direction": "lower_is_better",
                           "samples": [0, 0, 0, 0, 0]},
        })
        candidate = self.run_record("after", metrics={
            "errorCount": {"unit": "events", "direction": "lower_is_better",
                           "samples": [0, 0, 0, 0, 1]},
        })
        result = execute_tool(None, "compare_runtime_samples", {
            "baseline": baseline, "candidate": candidate,
        })
        metric = result["metrics"][0]
        self.assertEqual(metric["medianAdverseChangePercent"], 0)
        self.assertIsNone(metric["p95AdverseChangePercent"])
        self.assertEqual(metric["medianAdverseDelta"], 0)
        self.assertEqual(metric["p95AdverseDelta"], 1)
        self.assertEqual(metric["thresholdSignal"], "partially_unquantified")
        json.dumps(result, allow_nan=False)

    def test_input_and_thresholds_are_bounded(self):
        from mcp_core import execute_tool

        good = self.run_record()
        invalid_runs = [
            {**good, "schema": "unknown/1"},
            {**good, "unexpected": "field"},
            self.run_record(metrics={"bad name": {"unit": "ms", "direction": "lower_is_better",
                                                 "samples": [1, 2, 3, 4, 5]}}),
            self.run_record(metrics={"frameMs": {"unit": "ms", "direction": "lower_is_better",
                                                 "samples": [1, 2, 3, 4]}}),
            self.run_record(metrics={"frameMs": {"unit": "ms", "direction": "lower_is_better",
                                                 "samples": [1, 2, 3, 4, True]}}),
            self.run_record(playerCount=True),
        ]
        for bad in invalid_runs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    execute_tool(None, "compare_runtime_samples", {
                        "baseline": bad, "candidate": good,
                    })
        for threshold in (101, True, float("nan"), 10 ** 1000):
            with self.subTest(threshold=str(threshold)[:20]):
                with self.assertRaises(ValueError):
                    execute_tool(None, "compare_runtime_samples", {
                        "baseline": good, "candidate": good,
                        "regressionThresholdPercent": threshold,
                    })


class TestPerformanceAuditCoverage(unittest.TestCase):
    """perf_audit must distinguish exact class totals from bounded property inspection."""

    def audit(self, tree):
        from mcp_core import perf_audit_helper

        client = mock.Mock()
        client.submit_job.return_value = {"status": "done", "result": tree}
        return perf_audit_helper(client, {"path": "Workspace"}), client

    @staticmethod
    def part(name, *, anchored=True, can_query=True, can_collide=True):
        return {
            "name": name,
            "className": "Part",
            "childCount": 0,
            "properties": {
                "Anchored": anchored,
                "CanQuery": can_query,
                "CanCollide": can_collide,
            },
        }

    def test_consistent_summary_and_complete_hierarchy_have_complete_coverage(self):
        tree = {
            "name": "Workspace",
            "className": "Workspace",
            "childCount": 1,
            "children": [{
                "name": "Props",
                "className": "Model",
                "childCount": 2,
                "children": [
                    self.part("Anchored"),
                    {
                        "name": "Mesh",
                        "className": "MeshPart",
                        "childCount": 0,
                        "properties": {"Anchored": False, "CanQuery": False, "CanCollide": True},
                    },
                ],
            }],
            "totalDescendants": 3,
            "descendantClasses": {"Model": 1, "Part": 1, "MeshPart": 1},
        }
        result, client = self.audit(tree)

        client.submit_job.assert_called_once()
        self.assertEqual(client.submit_job.call_args.args[0], "inspect")
        request = client.submit_job.call_args.args[1]
        self.assertEqual(request["depth"], 20)
        self.assertEqual(request["maxChildren"], 500)
        self.assertTrue(request["descendantSummary"])
        self.assertEqual(result["partCount"], 2)
        self.assertEqual(result["uniqueMeshCount"], 1)
        self.assertEqual(result["modelCount"], 1)
        self.assertEqual(result["unanchoredCount"], 1)
        self.assertEqual(result["canQueryCanCollideMisuse"], 1)
        self.assertEqual(result["mobileVerdict"], "low")
        self.assertTrue(result["coverage"]["complete"])
        self.assertTrue(result["coverage"]["classSummaryComplete"])
        self.assertTrue(result["coverage"]["hierarchyComplete"])
        self.assertTrue(result["coverage"]["propertyMetricsComplete"])
        self.assertEqual(result["coverage"]["totalDescendants"], 3)
        self.assertEqual(result["coverage"]["partsInspected"], 2)

        # The selected root itself is outside GetDescendants(), so include it in totals.
        root_part = {
            "name": "SelectedMesh",
            "className": "MeshPart",
            "childCount": 0,
            "properties": {"Anchored": True, "CanQuery": True, "CanCollide": True},
            "totalDescendants": 0,
            "descendantClasses": {},
        }
        root_result, _ = self.audit(root_part)
        self.assertEqual(root_result["partCount"], 1)
        self.assertEqual(root_result["uniqueMeshCount"], 1)
        self.assertTrue(root_result["coverage"]["complete"])

    def test_truncated_tree_keeps_exact_class_totals_but_marks_partial_properties(self):
        tree = {
            "name": "Workspace",
            "className": "Workspace",
            "childCount": 1000,
            "childrenTruncated": True,
            "children": [self.part("Visible", anchored=False, can_query=False)],
            "totalDescendants": 1000,
            "descendantClasses": {"Part": 1000},
        }
        result, _ = self.audit(tree)
        coverage = result["coverage"]

        self.assertEqual(result["partCount"], 1000)
        self.assertEqual(result["mobileVerdict"], "moderate")
        self.assertEqual(result["unanchoredCount"], 1)
        self.assertEqual(result["canQueryCanCollideMisuse"], 1)
        self.assertTrue(coverage["classSummaryComplete"])
        self.assertFalse(coverage["hierarchyComplete"])
        self.assertFalse(coverage["propertyMetricsComplete"])
        self.assertFalse(coverage["complete"])
        self.assertEqual(coverage["partsInspected"], 1)
        self.assertEqual(coverage["partsTotal"], 1000)
        self.assertIn("child_limit", coverage["incompleteReasons"])
        self.assertTrue(any("1 of 1000 part instances" in warning for warning in result["warnings"]))

    def test_missing_or_inconsistent_summary_never_turns_a_partial_count_into_low(self):
        missing = {
            "name": "Workspace",
            "className": "Workspace",
            "childCount": 1,
            "children": [self.part("Visible")],
        }
        inconsistent = {
            **missing,
            "totalDescendants": 3,
            "descendantClasses": {"Part": 2},
        }
        for label, tree in (("missing", missing), ("inconsistent", inconsistent)):
            with self.subTest(summary=label):
                result, _ = self.audit(tree)
                self.assertEqual(result["partCount"], 1)
                self.assertEqual(result["mobileVerdict"], "unmeasured")
                self.assertFalse(result["coverage"]["classSummaryComplete"])
                self.assertIsNone(result["coverage"]["hierarchyComplete"])
                self.assertIsNone(result["coverage"]["propertyMetricsComplete"])
                self.assertEqual(result["coverage"]["countsSource"], "bounded_inspected_hierarchy")
                self.assertTrue(any("mobileVerdict is unmeasured" in warning
                                    for warning in result["warnings"]))

    def test_depth_limited_tree_reports_hidden_descendant_and_property_gap(self):
        tree = {"name": "Workspace", "className": "Workspace", "childCount": 1, "children": []}
        parent = tree
        for index in range(20):
            child = {"name": f"Folder{index}", "className": "Folder", "childCount": 1, "children": []}
            parent["children"] = [child]
            parent = child
        tree.update({"totalDescendants": 21, "descendantClasses": {"Folder": 20, "Part": 1}})

        result, _ = self.audit(tree)
        coverage = result["coverage"]
        self.assertEqual(result["partCount"], 1)
        self.assertEqual(result["mobileVerdict"], "low")
        self.assertFalse(coverage["hierarchyComplete"])
        self.assertFalse(coverage["propertyMetricsComplete"])
        self.assertEqual(coverage["depthLimitedNodes"], 1)
        self.assertIn("depth_limit", coverage["incompleteReasons"])
        self.assertEqual(coverage["partsInspected"], 0)
        self.assertEqual(coverage["partsTotal"], 1)


class TestV61DashboardU1U3(unittest.TestCase):
    """P5-U1..U3 — the posture panel, one MCP config per transport, and a phone pass.

    Offline on purpose: P4-D1 made the dashboard three files on disk, so the markup,
    the styles and the behaviour are all readable as data. What these tests cannot do
    is run a browser, and every claim below is chosen so that it does not pretend to.
    The panel's *behaviour* (banner conditions, escaping, degradation) is asserted by
    `tools/dashboard_harness.js`, which loads the real module into a stub DOM; these
    tests tie the two sides together and check the markup the behaviour renders into.
    """

    HARNESS = HERE / "tools" / "dashboard_harness.js"

    def html(self) -> str:
        return dashboard_source("index.html")

    def js(self) -> str:
        return dashboard_source("dashboard.js")

    def css(self) -> str:
        return dashboard_source("dashboard.css")

    def test_the_harness_fixtures_match_the_real_policy_report(self):
        # The harness drives renderPolicy() with hand-written report literals, and a
        # literal can drift from the function that produces it. This is the tie: a
        # renamed field in policy_report() fails here and names both sides.
        keys = re.search(r"const POLICY_REPORT_KEYS = \[(.*?)\];",
                         self.HARNESS.read_text(encoding="utf-8"), re.S)
        self.assertIsNotNone(keys, "the harness no longer declares POLICY_REPORT_KEYS")
        declared = sorted(re.findall(r"'([^']+)'", keys.group(1)))
        state = BridgeState(token="u1-fixture-token-000",
                            state_dir=tempfile.mkdtemp(prefix="arena-u1-"),
                            require_confirm="write")
        self.addCleanup(state._reaper_stop.set)
        self.assertEqual(declared, sorted(state.policy_report()))

    def test_the_operations_section_carries_every_element_the_panel_renders_into(self):
        html = self.html()
        pane = html.split('<section id="tab-ops"', 1)[1].split("</section>", 1)[0]
        for element_id in ("policy-card", "policy-banner", "policy-banner-title",
                           "policy-banner-msg", "policy-risk-pill", "policy-auth-mode",
                           "policy-gate-mode", "policy-bind", "policy-tunnel",
                           "policy-cors", "policy-tokens", "policy-risks", "policy-meta"):
            with self.subTest(element=element_id):
                self.assertIn(f'id="{element_id}"', pane,
                              "renderPolicy writes into an element the markup does not have")
        # The panel is the first thing in Operations: P0-S5's point was that an
        # exposed bridge was buried, and a panel below the fold is still buried.
        self.assertLess(pane.index('id="policy-card"'), pane.index('id="ops-tunnel-state"'))
        self.assertIn('role="alert"', pane)
        self.assertIn('data-act="refreshPolicy"', pane)
        self.assertIn('data-act="copyPolicyJson"', pane)
        # Every id the JS touches exists, in both directions.
        written = set(re.findall(r"policySet\('([a-z0-9-]+)'", self.js()))
        written |= set(re.findall(r"getElementById\('(policy-[a-z0-9-]+)'\)", self.js()))
        self.assertTrue(written)
        for element_id in sorted(written):
            self.assertIn(f'id="{element_id}"', html, element_id)

    def test_the_panel_reads_the_route_instead_of_recomputing_the_posture(self):
        js = self.js()
        # One implementation, three surfaces: if the panel computed its own risk level
        # it could disagree with the resource an agent reads, which is the whole thing
        # M2 existed to prevent.
        self.assertIn("opsJson('/api/policy')", js)
        self.assertIn("report.riskLevel", js)
        self.assertIn("report.exposed", js)
        # "Does not recompute" stated precisely: `riskLevel` may only ever be *read*
        # off the report (`report.riskLevel`), never assigned, and exposure is read
        # rather than derived from the bind/tunnel fields. A blunt
        # `assertNotIn("riskLevel =")` fails on the `==` in `report.riskLevel == null`,
        # which is the panel reading the report correctly.
        self.assertEqual([], re.findall(r"(?<!report\.)\briskLevel\s*=(?!=)", js),
                         "the panel assigns its own risk level instead of reading the report's")
        self.assertEqual([], re.findall(r"\bexposed\s*=(?!=)", js),
                         "the panel derives exposure instead of reading the report's")
        # Nor may it read a *different* surface's idea of the posture.
        self.assertEqual([], re.findall(r"health\.authMode", js),
                         "the panel reads authMode from /api/health instead of /api/policy")
        self.assertIn("auth.mode === 'open'", js)
        self.assertIn("gate.mode === 'off'", js)
        # The banner condition is the two configurations the handoff names, and the
        # panel says the report is a measurement rather than a guarantee.
        self.assertIn("openAuth || gateOff", js)
        self.assertIn("not a guarantee", js)

    def test_an_unreadable_report_clears_the_panel_rather_than_keeping_stale_numbers(self):
        js = self.js()
        self.assertIn("function policyUnavailable(reason)", js)
        self.assertIn("POLICY_REPORT = null", js)
        self.assertIn("'not measured'", js)
        self.assertIn("nothing below is a measurement", js)
        # refreshPolicy must not swallow the failure the way refreshOps swallows its
        # own: a stale queue depth is harmless, a stale posture is not.
        body = js.split("async function refreshPolicy(){", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("policyUnavailable(", body)
        self.assertNotIn("catch(_){}", body)
        # The reason is rendered as text, not markup: it can carry a server error string.
        self.assertIn("line.textContent =", body if "line.textContent" in body else js)

    def test_each_transport_gets_the_config_it_means(self):
        html, js = self.html(), self.js()
        # The single "Local or Tunnel" snippet is gone, and with it the fallback that
        # let a config labelled tunnel point at localhost.
        self.assertTrue('id="cfg-http"' not in html, "the single local-or-tunnel card is back")
        self.assertTrue("|| window.location.origin).replace" not in js,
                        "a config or prompt falls back to the local origin again")
        for element_id in ("cfg-http-local", "cfg-http-tunnel", "cfg-tunnel-state"):
            self.assertIn(f'id="{element_id}"', html)
        for transport in ("stdio", "local", "tunnel"):
            self.assertIn(f"""data-act="copyMcpConfig" data-args='["{transport}"]'""", html)
        for builder in ("function stdioMcpConfig()", "function localHttpMcpConfig()",
                        "function tunnelHttpMcpConfig(url)", "function renderTunnelConfig()"):
            self.assertIn(builder, js)
        self.assertIn("Refusing to hand out a localhost URL", js)
        self.assertIn("deliberately does not fall back", js)
        # Callers that pass no transport keep the old behaviour.
        self.assertIn("transport == null ? 'tunnel'", js)

    def test_every_glyph_only_button_has_an_aria_label(self):
        html = self.html()
        buttons = re.findall(r"<button\b[^>]*>(.*?)</button>", html, re.S)
        self.assertTrue(buttons)
        glyph_only = []
        for tag in re.findall(r"<button\b[^>]*>.*?</button>", html, re.S):
            inner = tag.split(">", 1)[1].rsplit("</button>", 1)[0]
            # Text with the HTML entities and the aria-hidden glyph spans removed.
            words = re.sub(r"<span aria-hidden=\"true\">.*?</span>", " ", inner, flags=re.S)
            words = re.sub(r"&#?\w+;", " ", words)
            words = re.sub(r"<[^>]+>", " ", words)
            if not words.strip():
                glyph_only.append(tag)
        self.assertTrue(glyph_only, "no glyph-only buttons found — the scan stopped matching")
        for tag in glyph_only:
            with self.subTest(button=tag[:70]):
                self.assertRegex(tag, r'aria-label="[^"]+"',
                                 "an icon-only button has no accessible name")
        # Decorative glyphs inside a labelled button must be hidden from AT.
        self.assertIn('<span aria-hidden="true">&#9209;</span>', html)
        self.assertGreaterEqual(html.count("aria-label="), 19)

    def test_the_phone_pass_neutralises_the_inline_widths_that_overflow_390(self):
        css, html = self.css(), self.html()
        self.assertIn("@media(max-width:430px)", css)
        block = css.split("@media(max-width:430px){", 1)[1].split("\n }", 1)[0]
        # 390 logical px minus main's 12px padding each side is what has to fit.
        for rule in ("main input,main select,main textarea", "width:100%!important",
                     "main div{min-width:0!important}", ".prompt-head", ".cmd-row",
                     ".toolbar", "flex-direction:column"):
            self.assertIn(rule, block, rule)
        widths = [int(n) for n in re.findall(r'style="[^"]*?\bwidth:\s*(\d+)px', html)]
        self.assertTrue(widths)
        self.assertLessEqual(max(widths), 366,
                             f"an inline width of {max(widths)}px cannot fit a 390px viewport "
                             "and the media query does not cover its selector")
        # `overflow-x:hidden` hides the symptom by clipping, which makes the control
        # unreachable rather than fixing the layout; the cause is handled above, and
        # the guard stays as a last resort.
        self.assertIn("html,body{max-width:100%;overflow-x:hidden}", css)
        self.assertIn("prefers-reduced-motion", css)

    def test_the_shortcuts_are_bound_guarded_and_documented(self):
        js, html = self.js(), self.html()
        self.assertIn("function bindKeyboardShortcuts()", js)
        self.assertIn("document.addEventListener('keydown', onDashboardKeydown)", js)
        boot = js.split("async function initBoot(){", 1)[1]
        self.assertIn("bindKeyboardShortcuts();", boot)
        self.assertIn("refreshPolicy();", boot)
        # The two guards that decide whether a shortcut is a feature or a defect.
        self.assertIn("isTypingTarget(ev.target)", js)
        self.assertIn("ev.ctrlKey || ev.metaKey || ev.altKey", js)
        self.assertIn("const CHORD_TARGETS = { o: 'ops', w: 'workflow' }", js)
        self.assertIn("`g` then `w` opens the Workflow canvas", js)
        self.assertIn("key === '/'", js)
        self.assertIn("=== 'r'", js)
        # Documented where an operator will look, without hard-coding the search
        # control to one tab as the dashboard adds more workbenches.
        self.assertIn("Keyboard Shortcuts (P5-U3)", js)
        self.assertIn("Security Posture Panel (Operations)", js)
        self.assertIn("MCP Config Per Transport (MCP Setup)", js)
        self.assertIn("opens the section with the first search field if this tab has none", js)
        self.assertIn("No search field on this tab. Opening the first search section.", js)
        # The panel and its controls are in the served page, not just the file.
        self.assertIn('id="policy-banner"', html)
        self.assertIn('aria-label="Refresh the security posture report"', html)

    def test_the_ui_linter_runs_on_the_converted_markup_and_states_its_limits(self):
        # The handoff asks for `audit_ui_layout` against the dashboard markup "if you
        # can extract it". It can be extracted, and this runs the real offline linter
        # on it — but read what it proves. `import_ui_from_web` is a heuristic
        # converter (it regex-matches tags and stacks what it finds), so the tree is a
        # *conversion* of the page, not the page: a web page scrolls and a ScreenGui
        # does not, so stacking 127 elements vertically overflows any finite height.
        # What is worth asserting is the axis the responsive pass is about — width —
        # plus the report's own admission that its bounds are derived, not measured.
        from mcp_core import import_ui_from_web_helper
        converted = import_ui_from_web_helper(None, {"html": self.html(), "deSlop": False})
        self.assertTrue(converted["ok"])
        self.assertGreater(converted["elementsConverted"], 100)
        report = audit_tree_on_viewport(converted["screenGuiTree"], 390.0, 844.0, "mobile")
        self.assertEqual(report["measuredFrom"], "derived",
                         "a derived-bounds report must not be readable as a measurement")
        self.assertEqual((report["width"], report["height"]), (390.0, 844.0))
        for element in report["elements"]:
            x, y, w, h = element["rect"]
            self.assertLessEqual(x + w, 390.0,
                                 f"{element['path']} is wider than a 390px viewport")
        for issue in report["issues"]:
            x, y, w, h = issue["rect"]
            self.assertLessEqual(x + w, 390.0,
                                 f"a horizontal overflow survived the phone pass: {issue['message']}")
            self.assertGreater(y + h, 844.0,
                               f"{issue['code']} is not the vertical-stacking artifact this "
                               "test expects, so the conversion changed shape")


class TestAnimationClips(unittest.TestCase):
    def test_native_keyframe_and_curve_sources_compile(self):
        import animation_clips
        from mcp_core import check_luau_source

        keyframe = animation_clips.build_clip({
            "name": "NativePose", "clipType": "keyframe_sequence",
            "tracks": [{"joint": "RightUpperArm", "parent": "UpperTorso", "keyframes": [
                {"time": 0, "rotation": [0, 0, 0], "easingStyle": "Cubic"},
                {"time": 1, "rotation": [0, 0, 90]},
            ]}],
        })
        self.assertEqual(keyframe["nativeClipType"], "keyframe_sequence")
        self.assertEqual(keyframe["generatedKeyframeCount"], 2)
        self.assertIn('Instance.new("KeyframeSequence")', keyframe["moduleSource"])
        self.assertIn('Instance.new("Pose")', keyframe["moduleSource"])
        self.assertIn('AnimationClipProvider', keyframe["previewSource"])
        self.assertIn('"weight"] = 0', keyframe["moduleSource"])
        self.assertEqual(keyframe["nativeTracks"][0]["keyframes"][0]["easingStyle"], "CubicV2")
        self.assertTrue(any("CubicV2" in warning for warning in keyframe["warnings"]))
        self.assertIn("previewMode = \"registration_only\"", keyframe["previewSource"])

        curve = animation_clips.build_clip({
            "clipType": "curve_animation",
            "previewAnimator": "Workspace.Rig.AnimationController.Animator",
            "tracks": [{"joint": "RightUpperArm", "parent": "UpperTorso", "keyframes": [
                {"time": 0, "position": [0, 0, 0], "rotation": [0, 0, 0]},
                {"time": 1, "position": [1, 2, 3], "rotation": [0, 0, 90],
                 "interpolation": "cubic", "rightTangent": [0, 0, 10]},
            ]}],
        })
        self.assertEqual(curve["nativeClipType"], "curve_animation")
        self.assertIn('Instance.new("CurveAnimation")', curve["moduleSource"])
        self.assertIn('Instance.new("Vector3Curve")', curve["moduleSource"])
        self.assertIn('Instance.new("EulerRotationCurve")', curve["moduleSource"])
        self.assertIn("math.rad", curve["moduleSource"])
        self.assertIn("Workspace.Rig.AnimationController.Animator", curve["previewSource"])
        self.assertIn("LoadAnimation", curve["previewSource"])
        self.assertIn("track:Play(0)", curve["previewSource"])

        cframe = animation_clips.build_clip({
            "clipType": "curve_animation", "previewTime": 0.5,
            "tracks": [{"joint": "Root", "keyframes": [
                {"time": 0, "cframe": [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"time": 1, "cframe": [1, 2, 3, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                 "interpolation": "cubic", "leftTangent": 0.25, "rightTangent": 0.5},
            ]}],
        })
        self.assertIn("RotationCurveKey.new", cframe["moduleSource"])
        self.assertIn('"rotationEncoding"] = "cframe"', cframe["moduleSource"])
        self.assertEqual(cframe["nativeTracks"][0]["keyframes"][1]["rightTangent"], 0.5)
        self.assertIn("key.RightTangent = saved.rightTangent", cframe["moduleSource"])
        self.assertIn("Root", cframe["sampled"]["poses"])
        for result in (keyframe, curve, cframe):
            for source, suffix in ((result["moduleSource"], ".luau"), (result["previewSource"], "_preview.luau")):
                syntax = check_luau_source(source, result["moduleName"] + suffix)
                if syntax.get("toolchainAvailable"):
                    self.assertTrue(syntax.get("syntaxOk"), syntax.get("compileErrors"))

    def test_property_types_sampling_and_compatibility_adapters(self):
        import animation_clips

        property_clip = animation_clips.build_clip({
            "clipType": "property_tracks", "previewTime": 0.5,
            "propertyTracks": [
                {"target": "PlayerGui.HUD.Button", "property": "Transparency", "type": "number",
                 "keyframes": [{"time": 0, "value": 0}, {"time": 1, "value": 1}]},
                {"target": "PlayerGui.HUD.Button", "property": "Size", "type": "udim2",
                 "keyframes": [{"time": 0, "value": [0, 0, 0, 0]}, {"time": 1, "value": [1, 10, 1, 20]}]},
                {"target": "PlayerGui.HUD.Button", "property": "Visible", "type": "boolean",
                 "keyframes": [{"time": 0, "value": False}, {"time": 1, "value": True}]},
            ],
        })
        self.assertEqual(property_clip["clipType"], "property_tracks")
        self.assertEqual(property_clip["sampled"]["PlayerGui.HUD.Button.Transparency"], 0.5)
        self.assertEqual(property_clip["sampled"]["PlayerGui.HUD.Button.Size"], [0.5, 5.0, 0.5, 10.0])
        self.assertFalse(property_clip["sampled"]["PlayerGui.HUD.Button.Visible"])
        self.assertIn("RunService.Heartbeat", property_clip["moduleSource"])
        self.assertIn("UDim2.new", property_clip["moduleSource"])

        animora_project = {
            "version": 1, "name": "AnimoraDemo", "looped": True, "priority": "Action",
            "tracks": {
                "Root": [
                    {"t": 0, "cf": [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "e": "Linear", "d": "In"},
                    {"t": 1, "cf": [0, 1, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "e": "Cubic", "d": "Out"},
                ],
                "@CameraFOV": [
                    {"t": 0, "cf": [70, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "e": "Linear", "d": "In"},
                    {"t": 1, "cf": [35, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "e": "Linear", "d": "In"},
                ],
            },
        }
        imported = animation_clips.build_clip({"source": "animora", "project": animora_project})
        self.assertEqual(imported["clipType"], "combined")
        self.assertEqual(imported["propertyTracks"][0]["property"], "FieldOfView")
        self.assertEqual(imported["compatibility"]["license"], "MIT")
        self.assertTrue(any("runtime adapter" in warning for warning in imported["warnings"]))

        ui_project = {"name": "UIDemo", "propertyTracks": [{
            "target": "PlayerGui.HUD.Label", "property": "TextTransparency", "type": "number",
            "keyframes": [{"time": 0, "value": 1}, {"time": 1, "value": 0}],
        }]}
        ui_import = animation_clips.build_clip({"source": "UIAnimator", "project": ui_project})
        self.assertEqual(ui_import["clipType"], "property_tracks")
        self.assertEqual(ui_import["compatibility"]["source"], "ui_animator")
        self.assertTrue(any("extracted JSON" in warning for warning in ui_import["warnings"]))

        numeric_ui = {"propertyTracks": [{
            "target": "PlayerGui.HUD.Label", "property": "Visible", "type": "boolean",
            "keyframes": [{"time": 0, "value": [0]}, {"time": 1, "value": [1]}],
        }]}
        numeric_import = animation_clips.build_clip({"source": "UIAnimator", "project": numeric_ui})
        self.assertEqual(numeric_import["sampled"]["PlayerGui.HUD.Label.Visible"], False)
        self.assertEqual(numeric_import["propertyTracks"][0]["keyframes"][1]["values"], [1.0])

        eclipse_project = {
            "name": "EclipseWave", "loop": True, "priority": "Action",
            "keyframes": [
                {"time": 0, "poses": {"Right Arm": {"pos": [0, 0, 0], "rot": [0, 0, 0]}}},
                {"time": 0.5, "poses": {"Right Arm": {"pos": [1, 2, 3], "rot": [10, 20, 30], "easing": "Cubic"}}},
            ],
        }
        eclipse = animation_clips.build_clip({
            "source": "eclipse", "project": eclipse_project,
            "parents": {"Right Arm": "Torso", "Torso": "HumanoidRootPart"},
        })
        self.assertEqual(eclipse["compatibility"]["source"], "eclipse_mcp")
        self.assertFalse(eclipse["compatibility"]["liveBridge"])
        self.assertEqual(eclipse["nativeTracks"][0]["parent"], "Torso")
        self.assertIn('math.rad(saved.rotation[1])', eclipse["moduleSource"])
        self.assertTrue(any("parent links" in warning for warning in animation_clips.build_clip({
            "source": "eclipse_mcp", "project": eclipse_project,
        })["warnings"]))

        from animation_compat import compatibility_metadata
        self.assertEqual(compatibility_metadata("myanimator")["license"], "MIT")
        with self.assertRaisesRegex(ValueError, "reference-only"):
            animation_clips.build_clip({"source": "myanimator", "project": {}})

    def test_animation_validation_rejects_unsafe_or_lossy_input(self):
        import animation_clips

        invalid = [
            {"clipType": "property_tracks", "tracks": []},
            {"installInStudio": "false"},
            {"previewInStudio": 1},
            {"previewAnimator": "bad..path"},
            {"parents": []},
            {"clipType": "property_tracks", "tracks": [{"target": "Workspace.Part", "property": "Visible", "type": "boolean",
                                                          "keyframes": [{"time": 0, "value": [2]}, {"time": 1, "value": [1]}]}]},
            {"clipType": "keyframe_sequence", "tracks": [{"joint": "A", "parent": "B", "keyframes": [{"time": 0}, {"time": 1}]},
                                                          {"joint": "B", "parent": "A", "keyframes": [{"time": 0}, {"time": 1}]}]},
            {"clipType": "keyframe_sequence", "tracks": [{"joint": "A", "keyframes": [
                {"time": 0}, {"time": 1, "rightTangent": [1, 0, 0]},
            ]}]},
            {"clipType": "curve_animation", "tracks": [{"joint": "A", "keyframes": [
                {"time": 0}, {"time": 1, "interpolation": "linear", "rightTangent": [1, 0, 0]},
            ]}]},
            {"clipType": "property_tracks", "tracks": [{"target": "bad..path", "property": "Visible", "type": "boolean",
                                                          "keyframes": [{"time": 0, "value": False}, {"time": 1, "value": True}]}]},
            {"clipType": "property_tracks", "tracks": [{"target": "Workspace.Part", "property": "Visible", "type": "boolean",
                                                          "keyframes": [{"time": 0, "value": False}, {"time": 1, "value": True, "interpolation": "linear"}]}]},
        ]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                animation_clips.build_clip(args)

    def test_animation_mcp_policy_and_studio_fixture(self):
        from mcp_core import (CONFIRM_GATED_TOOLS, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)
        from mcp_core import NoPeerError

        self.assertIn("build_animation_clip", TOOL_MAP)
        self.assertIn("build_animation_clip", CONFIRM_GATED_TOOLS)
        self.assertTrue(is_tool_call_read_only("build_animation_clip", {}))
        self.assertFalse(is_tool_call_read_only("build_animation_clip", {"installInStudio": True}))
        self.assertFalse(is_tool_call_read_only("build_animation_clip", {"previewInStudio": True}))
        self.assertEqual(validate_action_arguments("build_animation_clip", {"clipType": "property_tracks", "tracks": []}),
                         "property_tracks requires a non-empty property track array")
        offline = execute_tool(None, "build_animation_clip", {"clipType": "curve_animation"})
        self.assertTrue(offline["ok"])
        self.assertEqual(offline["nativeClipType"], "curve_animation")

        client = mock.Mock()
        client.health.return_value = {"studio_connected": True}
        def submit(kind, payload=None, **_kwargs):
            if kind == "run_luau":
                value = {"ok": True, "studioOnly": True, "kind": "fixture"}
                return {"status": "done", "result": {"value": value, "returned": json.dumps(value)}}
            return {"status": "done", "result": {"ok": True, "written": []}}
        client.submit_job.side_effect = submit
        combined_args = {
            "clipType": "combined", "nativeClipType": "curve_animation",
            "tracks": [{"joint": "Root", "keyframes": [{"time": 0}, {"time": 1}]}],
            "propertyTracks": [{"target": "Workspace.Part", "property": "Transparency", "type": "number",
                                "keyframes": [{"time": 0, "value": 0}, {"time": 1, "value": 1}]}],
            "installInStudio": True, "previewInStudio": True,
        }
        installed = execute_tool(client, "build_animation_clip", combined_args)
        self.assertTrue(installed["installedInStudio"])
        self.assertTrue(installed["previewedInStudio"])
        self.assertEqual(installed["studioPath"], "ReplicatedStorage.AnimationClip_Clip")
        self.assertEqual(len(installed["studioPreview"]), 2)
        kinds = [call.args[0] for call in client.submit_job.call_args_list]
        self.assertIn("batch_write", kinds)
        self.assertEqual(kinds.count("run_luau"), 2)

        client.health.return_value = {"studio_connected": False}
        with self.assertRaises(NoPeerError):
            execute_tool(client, "build_animation_clip", {"installInStudio": True})


class TestAnimationAndVirtualStudio(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="arena-virtual-studio-test-")
        self.addCleanup(self.temp_dir.cleanup)
        env_patch = mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": self.temp_dir.name})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        import virtual_studio
        self.vs = virtual_studio

    @staticmethod
    def workspace_tree(extra_children=None):
        return {
            "name": "Workspace",
            "className": "Workspace",
            "children": [
                {"name": "Baseplate", "className": "Part", "properties": {
                    "Size": [64, 2, 64], "Position": [0, -1, 0], "Anchored": True,
                    "Color": {"__t": "Color3", "v": [0.18, 0.38, 0.28]},
                }},
                {"name": "SpawnLocation", "className": "SpawnLocation", "properties": {
                    "Size": [8, 1, 8], "Position": [0, 0.5, 16], "Anchored": True,
                }},
                *(extra_children or []),
            ],
        }

    def test_animation_presets_custom_tracks_and_bounded_sampling(self):
        import animation_workbench as workbench

        preset = workbench.build_animation({"preset": "idle_breathe", "previewTime": 0.4})
        self.assertEqual(preset["preset"], "idle_breathe")
        self.assertGreater(preset["duration"], 0)
        self.assertIn("Motor6D.Transform", preset["moduleSource"])
        self.assertIn("function Animation.Sample", preset["moduleSource"])
        self.assertEqual(len(preset["sampledPose"]), 2)

        custom = workbench.build_animation({
            "preset": "custom", "name": "Wave!", "previewTime": 0.25,
            "tracks": [{"joint": "RightShoulder", "keyframes": [
                {"time": 0, "rotation": [0, 0, 0]},
                {"time": 0.5, "rotation": [0, 0, 120]},
                {"time": 1, "rotation": [0, 0, 0]},
            ]}],
        })
        self.assertEqual(custom["moduleName"], "Animation_Wave")
        self.assertEqual(custom["sampledPose"][0]["rotation"], [0.0, 0.0, 60.0])
        self.assertIn("RightShoulder", custom["moduleSource"])

        invalid = [
            {"preset": "custom", "tracks": []},
            {"preset": "custom", "tracks": [{"joint": "Root", "keyframes": [
                {"time": 0}, {"time": 0},
            ]}]},
            {"preset": "custom", "tracks": [{"joint": "Bad\\\"Joint", "keyframes": [
                {"time": 0}, {"time": 1},
            ]}]},
            {"preset": "custom", "tracks": [{"joint": "Root", "keyframes": [
                {"time": 0}, {"time": 121},
            ]}]},
        ]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                workbench.validate_animation_args(args)

    def test_animation_mcp_registration_dispatch_and_policy(self):
        from mcp_core import (CONFIRM_GATED_TOOLS, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        self.assertIn("build_rig_animation", TOOL_MAP)
        self.assertIn("build_rig_animation", CONFIRM_GATED_TOOLS)
        self.assertTrue(is_tool_call_read_only("build_rig_animation", {}))
        self.assertFalse(is_tool_call_read_only("build_rig_animation", {"installInStudio": True}))
        self.assertTrue(validate_action_arguments("build_rig_animation", {
            "preset": "custom", "tracks": [],
        }))
        result = execute_tool(None, "build_rig_animation", {
            "preset": "wave", "name": "TestWave", "previewTime": 0.5,
        })
        self.assertTrue(result["ok"])
        self.assertIn("moduleSource", result)
        self.assertEqual(result["name"], "TestWave")

    def test_virtual_studio_fork_manifest_and_hash_pinned_restore(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        baseline = self.vs.create_stage("Release baseline", services={
            "Workspace": {"properties": {"Gravity": 196.2}, "children": [{
                "name": "Anchor", "className": "Part", "properties": {"Anchored": True},
            }]},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "ModuleScript", "source": "return 'source-must-not-enter-manifest'",
            }]},
        })
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "manifest"}))
        self.assertFalse(is_tool_call_read_only("virtual_studio", {"action": "clone"}))
        self.assertFalse(is_tool_call_read_only("virtual_studio", {"action": "restore"}))
        self.assertIn("clone", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("manifest", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertTrue(validate_action_arguments("virtual_studio", {
            "action": "restore", "stageId": "candidate", "baseStageId": baseline["stageId"],
            "expectedHash": "a" * 64, "confirmRestore": True,
        }))
        self.assertFalse(validate_action_arguments("virtual_studio", {
            "action": "restore", "stageId": "candidate", "baseStageId": baseline["stageId"],
            "expectedHash": "a" * 64, "expectedBaseHash": "b" * 64,
            "confirmRestore": True,
        }))

        candidate = execute_tool(None, "virtual_studio", {
            "action": "clone", "stageId": baseline["stageId"], "name": "Release candidate",
        })
        self.assertTrue(candidate["ok"])
        self.assertEqual(candidate["contentHash"], baseline["contentHash"])
        self.assertEqual(candidate["clonedFrom"]["stageId"], baseline["stageId"])
        self.assertEqual(candidate["simulationStatus"], "not_run")
        self.assertFalse(candidate["exported"])
        untested_manifest = self.vs.stage_manifest(candidate["stageId"])
        self.assertEqual(untested_manifest["preflight"]["status"], "not_run")
        self.assertFalse(untested_manifest["preflight"]["passed"])

        preflight = self.vs.simulate_stage(candidate["stageId"], luau_check=lambda source, filename: {
            "syntaxOk": True, "undefinedGlobals": [], "checksPerformed": {"syntax": True},
            "backend": "test-parser", "compileErrors": [],
        })
        self.assertEqual(preflight["simulation"]["status"], "passed")
        exported = self.vs.export_stage(candidate["stageId"])
        manifest = execute_tool(None, "virtual_studio", {
            "action": "manifest", "stageId": candidate["stageId"],
        })
        self.assertEqual(manifest["schema"], "arena-virtual-studio-manifest/1")
        self.assertTrue(manifest["preflight"]["passed"])
        self.assertTrue(manifest["artifact"]["matchesCurrentContent"])
        self.assertEqual(manifest["artifact"]["sha256"], exported["artifactSha256"])
        self.assertNotIn("source-must-not-enter-manifest", json.dumps(manifest))
        digest = manifest.pop("manifestSha256")
        self.assertIs(manifest.pop("ok"), True, "the MCP response wrapper is not part of the manifest digest")
        self.assertEqual(hashlib.sha256(self.vs._canonical_json(manifest)).hexdigest(), digest)
        manifest["ok"] = True
        manifest["manifestSha256"] = digest
        inspector = MCPDispatcher(BridgeClient(read_only=True))
        self.assertFalse(inspector._invoke_tool("virtual_studio", {
            "action": "manifest", "stageId": candidate["stageId"],
        })["isError"])

        changed_services = copy.deepcopy(self.vs.inspect_stage(candidate["stageId"], include_source=True)["services"])
        changed_services["Workspace"]["properties"]["Gravity"] = 140
        changed = self.vs.update_stage(candidate["stageId"], services=changed_services)
        self.assertEqual(changed["revision"], 2)
        stale_manifest = self.vs.stage_manifest(candidate["stageId"])
        self.assertEqual(stale_manifest["preflight"]["status"], "not_run")
        self.assertFalse(stale_manifest["preflight"]["passed"])
        self.assertFalse(stale_manifest["artifact"]["recorded"])

        with self.assertRaisesRegex(ValueError, "confirmRestore"):
            self.vs.restore_stage(candidate["stageId"], baseline["stageId"],
                                  changed["contentHash"], baseline["contentHash"], False)
        with self.assertRaisesRegex(ValueError, "target draft changed since review"):
            self.vs.restore_stage(candidate["stageId"], baseline["stageId"],
                                  "0" * 64, baseline["contentHash"], True)
        with self.assertRaisesRegex(ValueError, "baseline draft changed since review"):
            self.vs.restore_stage(candidate["stageId"], baseline["stageId"],
                                  changed["contentHash"], "0" * 64, True)

        restored = execute_tool(None, "virtual_studio", {
            "action": "restore", "stageId": candidate["stageId"],
            "baseStageId": baseline["stageId"], "expectedHash": changed["contentHash"],
            "expectedBaseHash": baseline["contentHash"], "confirmRestore": True,
        })
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["changed"])
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["contentHash"], baseline["contentHash"])
        self.assertEqual(restored["simulationStatus"], "not_run")
        self.assertFalse(restored["exported"])

    def test_virtual_studio_verifies_export_bytes_and_saved_manifests(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        stage = self.vs.create_stage("Artifact integrity", services={
            "Workspace": {"properties": {}, "children": [{
                "name": "Floor", "className": "Part", "properties": {"Anchored": True},
            }]},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "ModuleScript", "source": "return 'must-not-be-saved-in-manifest'",
            }]},
        })
        stage_id = stage["stageId"]
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "verify_export"}))
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "verify_manifest"}))
        self.assertFalse(is_tool_call_read_only("virtual_studio", {"action": "save_manifest"}))
        for action in ("verify_export", "save_manifest", "verify_manifest"):
            self.assertIn(action, TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("manifestSha256", validate_action_arguments("virtual_studio", {
            "action": "verify_manifest", "stageId": stage_id,
        }))
        self.assertFalse(validate_action_arguments("virtual_studio", {
            "action": "verify_manifest", "stageId": stage_id, "manifestSha256": "a" * 64,
        }))

        missing = execute_tool(None, "virtual_studio", {"action": "verify_export", "stageId": stage_id})
        self.assertEqual(missing["status"], "no_receipt")
        exported = self.vs.export_stage(stage_id)
        verified_export = execute_tool(None, "virtual_studio", {"action": "verify_export", "stageId": stage_id})
        self.assertTrue(verified_export["verified"])
        self.assertEqual(verified_export["actualSha256"], exported["artifactSha256"])
        self.assertNotIn("outputFile", verified_export)
        self.assertNotIn(exported["outputFile"], json.dumps(verified_export))

        artifact_path = Path(exported["outputFile"])
        artifact_path.write_bytes(artifact_path.read_bytes() + b"tampered")
        mismatch = self.vs.verify_export(stage_id)
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertFalse(mismatch["sha256Matches"])
        self.vs.export_stage(stage_id)

        saved = execute_tool(None, "virtual_studio", {"action": "save_manifest", "stageId": stage_id})
        manifest_path = self.vs._manifest_path(stage_id)
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["manifestFile"], manifest_path.name)
        self.assertEqual(manifest_path.stat().st_mode & 0o777, 0o600)
        saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertNotIn("ok", saved_manifest)
        self.assertNotIn("must-not-be-saved-in-manifest", json.dumps(saved_manifest))
        verified_manifest = execute_tool(None, "virtual_studio", {
            "action": "verify_manifest", "stageId": stage_id,
            "manifestSha256": saved["manifestSha256"],
        })
        self.assertTrue(verified_manifest["verified"])
        self.assertEqual(verified_manifest["status"], "verified")
        self.assertNotIn(str(manifest_path), json.dumps(verified_manifest))

        inspector = MCPDispatcher(BridgeClient(read_only=True))
        for args in ({"action": "verify_export", "stageId": stage_id}, {
            "action": "verify_manifest", "stageId": stage_id,
            "manifestSha256": saved["manifestSha256"],
        }):
            self.assertFalse(inspector._invoke_tool("virtual_studio", args)["isError"])

        saved_manifest["stage"]["name"] = "changed without recomputing digest"
        manifest_path.write_text(json.dumps(saved_manifest), encoding="utf-8")
        invalid_manifest = self.vs.verify_saved_manifest(stage_id, saved["manifestSha256"])
        self.assertEqual(invalid_manifest["status"], "invalid")
        self.assertFalse(invalid_manifest["verified"])

        saved_again = self.vs.save_stage_manifest(stage_id)
        changed_services = copy.deepcopy(self.vs.inspect_stage(stage_id, include_source=True)["services"])
        changed_services["Workspace"]["properties"]["Gravity"] = 128
        self.vs.update_stage(stage_id, services=changed_services)
        stale_manifest = self.vs.verify_saved_manifest(stage_id, saved_again["manifestSha256"])
        self.assertEqual(stale_manifest["status"], "stale")
        self.assertFalse(stale_manifest["matchesCurrentContent"])

    def test_virtual_studio_script_inventory_and_local_asset_audit_are_bounded(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        stage = self.vs.create_stage("Audit draft", services={
            "Workspace": {"properties": {}, "children": [{
                "name": "Image", "className": "Decal", "properties": {
                    "Texture": "rbxasset://arena_assets/missing-for-test.png",
                },
            }]},
            "ServerScriptService": {"properties": {}, "children": [
                {"name": "Main", "className": "ModuleScript", "source": "return 'inventory-source-marker'"},
                {"name": "Main", "className": "Script", "source": "print('rbxassetid://123456')"},
            ]},
        })
        stage_id = stage["stageId"]
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "script_inventory"}))
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "audit_assets"}))
        for action in ("script_inventory", "audit_assets"):
            self.assertIn(action, TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("between 0 and 5000", validate_action_arguments("virtual_studio", {
            "action": "script_inventory", "stageId": stage_id, "cursor": True,
        }))
        self.assertIn("between 1 and 100", validate_action_arguments("virtual_studio", {
            "action": "audit_assets", "stageId": stage_id, "limit": 101,
        }))

        first_page = execute_tool(None, "virtual_studio", {
            "action": "script_inventory", "stageId": stage_id, "limit": 1,
        })
        self.assertEqual(first_page["summary"]["totalScripts"], 2)
        self.assertEqual(first_page["summary"]["returned"], 1)
        self.assertEqual(first_page["summary"]["nextCursor"], 1)
        second_page = execute_tool(None, "virtual_studio", {
            "action": "script_inventory", "stageId": stage_id, "cursor": 1, "limit": 1,
        })
        self.assertIsNone(second_page["summary"]["nextCursor"])
        combined = first_page["scripts"] + second_page["scripts"]
        self.assertEqual(len({row["path"] for row in combined}), 2)
        self.assertTrue(all(row["sourceSha256"] and row["sourceBytes"] for row in combined))
        self.assertNotIn("inventory-source-marker", json.dumps(first_page) + json.dumps(second_page))

        audit = execute_tool(None, "virtual_studio", {"action": "audit_assets", "stageId": stage_id})
        self.assertFalse(audit["ok"])
        self.assertEqual(audit["scanned"]["instances"], 3)
        self.assertEqual(audit["scanned"]["scripts"], 2)
        self.assertEqual(audit["missingKitAssetsTotal"], 1)
        self.assertEqual(audit["missingKitAssets"][0]["value"], "missing-for-test.png")
        self.assertEqual(audit["cloudIdsTotal"], 1)
        self.assertNotIn("kitRoot", audit)
        self.assertNotIn("inventory-source-marker", json.dumps(audit))

        inspector = MCPDispatcher(BridgeClient(read_only=True))
        for args in ({"action": "script_inventory", "stageId": stage_id, "limit": 1},
                     {"action": "audit_assets", "stageId": stage_id}):
            self.assertFalse(inspector._invoke_tool("virtual_studio", args)["isError"])

    def test_virtual_studio_instance_inventory_filters_and_paginates_without_values(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        stage = self.vs.create_stage("Instance inventory draft", services={
            "Workspace": {"properties": {"Gravity": 196.2}, "children": [
                {"name": "Beacon", "className": "Part", "tags": ["Interactable"],
                 "properties": {"Transparency": 0.25}, "attributes": {"PrivateToken": "instance-value-marker"}},
                {"name": "Beacon", "className": "Part", "tags": ["Decoration"],
                 "properties": {"Transparency": 0.5}},
            ]},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "Script", "source": "return 'instance-source-marker'",
            }]},
        })
        stage_id = stage["stageId"]
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "instance_inventory"}))
        self.assertIn("instance_inventory", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        schema_properties = TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]
        self.assertTrue({"className", "nameContains", "tag"}.issubset(schema_properties))
        self.assertIn("between 0 and 5000", validate_action_arguments("virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "cursor": True,
        }))
        self.assertIn("valid Roblox class identifier", validate_action_arguments("virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "className": "Bad Class",
        }))
        self.assertIn("at most 100 characters", validate_action_arguments("virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "nameContains": "x" * 101,
        }))
        self.assertIn("non-empty string", validate_action_arguments("virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "tag": "   ",
        }))

        first = execute_tool(None, "virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "service": "Workspace",
            "className": "Part", "nameContains": "bea", "cursor": 0, "limit": 1,
        })
        second = execute_tool(None, "virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "service": "Workspace",
            "className": "Part", "nameContains": "BEA", "cursor": 1, "limit": 1,
        })
        self.assertEqual(first["summary"]["totalInstances"], 3)
        self.assertEqual(first["summary"]["matches"], 2)
        self.assertEqual(first["summary"]["nextCursor"], 1)
        self.assertIsNone(second["summary"]["nextCursor"])
        self.assertNotEqual(first["instances"][0]["path"], second["instances"][0]["path"])
        self.assertTrue(first["instances"][0]["path"].endswith("Beacon[1]"))
        self.assertTrue(second["instances"][0]["path"].endswith("Beacon[2]"))
        tagged = execute_tool(None, "virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "service": "Workspace", "tag": "Interactable",
        })
        self.assertEqual(tagged["summary"]["matches"], 1)
        self.assertEqual(tagged["instances"][0]["tags"], ["Interactable"])
        self.assertTrue(first["instances"][0]["hasSource"] is False)
        combined = json.dumps([first, second, tagged])
        self.assertNotIn("instance-value-marker", combined)
        self.assertNotIn("instance-source-marker", combined)
        self.assertNotIn("Transparency", combined)

        inspector = MCPDispatcher(BridgeClient(read_only=True))
        self.assertFalse(inspector._invoke_tool("virtual_studio", {
            "action": "instance_inventory", "stageId": stage_id, "limit": 1,
        })["isError"])

    def test_virtual_studio_dependency_audit_resolves_only_bounded_local_paths(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        source = """local core = require(script.Parent.Parent.Modules.Core)
local shared = require(ReplicatedStorage.Shared)
local duplicate = require(script.Parent.Parent.Modules.Dup)
local missing = require(script.Parent.Parent.Modules.Missing)
local data = require(script.Parent.Parent.Modules.Data)
local external = require(123456789)
local dynamic = require(moduleVariable)
local waited = require(script.Parent.Parent.Modules:WaitForChild("Core"))
"""
        stage = self.vs.create_stage("Dependency audit draft", services={
            "Workspace": {"properties": {}, "children": []},
            "ReplicatedStorage": {"properties": {}, "children": [{
                "name": "Shared", "className": "ModuleScript", "source": "return 'dependency-source-marker'",
            }]},
            "ServerScriptService": {"properties": {}, "children": [
                {"name": "Code", "className": "Folder", "children": [{
                    "name": "Runner", "className": "Script", "source": source,
                }]},
                {"name": "Modules", "className": "Folder", "children": [
                    {"name": "Core", "className": "ModuleScript", "source": "return true"},
                    {"name": "Dup", "className": "ModuleScript", "source": "return 1"},
                    {"name": "Dup", "className": "ModuleScript", "source": "return 2"},
                    {"name": "Data", "className": "Folder"},
                ]},
            ]},
            "StarterPlayer": {"properties": {}, "children": [{
                "name": "Later", "className": "LocalScript", "source": "return 'later-source-marker'",
            }]},
        })
        stage_id = stage["stageId"]
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "dependency_audit"}))
        self.assertIn("dependency_audit", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("between 1 and 30", validate_action_arguments("virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "timeBudgetSeconds": 31,
        }))
        self.assertIn("between 1 and 200", validate_action_arguments("virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "scriptLimit": 201,
        }))
        self.assertIn("between 0 and 100000", validate_action_arguments("virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "cursor": True,
        }))

        first = execute_tool(None, "virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "cursor": 0, "limit": 3,
        })
        second = execute_tool(None, "virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "cursor": 3, "limit": 20,
        })
        summary = first["summary"]
        self.assertEqual(summary["moduleScripts"], 4)
        self.assertEqual(summary["totalRequires"], 8)
        self.assertEqual({key: summary[key] for key in (
            "resolved", "ambiguous", "unresolved", "not_module", "external", "dynamic",
        )}, {"resolved": 2, "ambiguous": 1, "unresolved": 1, "not_module": 1, "external": 1, "dynamic": 2})
        self.assertTrue(first["coverage"]["complete"])
        self.assertEqual(first["coverage"]["scriptsFound"], 6)
        self.assertEqual(first["summary"]["nextCursor"], 3)
        self.assertIsNone(second["summary"]["nextCursor"])
        references = first["references"] + second["references"]
        self.assertTrue(all(row["line"] >= 1 and row["column"] >= 1 for row in references))
        resolved = [row for row in references if row["status"] == "resolved"]
        self.assertEqual({row["targetPath"] for row in resolved}, {
            "/ServerScriptService/Modules[1]/Core[1]", "/ReplicatedStorage/Shared[1]",
        })
        self.assertEqual([row["externalAssetId"] for row in references if row["status"] == "external"], ["123456789"])
        self.assertNotIn("dependency-source-marker", json.dumps([first, second]))
        self.assertNotIn("later-source-marker", json.dumps([first, second]))
        self.assertNotIn("local core =", json.dumps([first, second]))

        bounded = execute_tool(None, "virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "scriptLimit": 1,
        })
        self.assertFalse(bounded["coverage"]["complete"])
        self.assertEqual(bounded["coverage"]["unscannedScripts"], 5)
        self.assertEqual(bounded["coverage"]["truncatedReason"], "script_limit")

        flood_stage = self.vs.create_stage("Dependency result cap", tree={
            "name": "Workspace", "className": "Workspace", "children": [],
        })
        flood_services = copy.deepcopy(self.vs.inspect_stage(flood_stage["stageId"])["services"])
        flood_services["ServerScriptService"]["children"] = [{
            "name": "ManyRequires", "className": "Script",
            "source": ("require(dynamicModule)" + chr(10)) * (self.vs.MAX_DEPENDENCY_REFERENCES + 1),
        }]
        flood_stage = self.vs.update_stage(flood_stage["stageId"], services=flood_services)
        capped = execute_tool(None, "virtual_studio", {
            "action": "dependency_audit", "stageId": flood_stage["stageId"], "limit": 1,
        })
        self.assertEqual(capped["summary"]["totalRequires"], self.vs.MAX_DEPENDENCY_REFERENCES)
        self.assertFalse(capped["coverage"]["complete"])
        self.assertEqual(capped["coverage"]["truncatedReason"], "reference_limit")

        inspector = MCPDispatcher(BridgeClient(read_only=True))
        self.assertFalse(inspector._invoke_tool("virtual_studio", {
            "action": "dependency_audit", "stageId": stage_id, "limit": 2,
        })["isError"])

    def test_virtual_studio_security_audit_runs_twenty_bounded_source_free_checks(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        source = """-- TODO review before release
local api_key = "0123456789abcdef-secret"
local HttpService = game:GetService("HttpService")
local response = HttpService:GetAsync("http://example.invalid/data")
local module = require(123456)
loadstring("print(1)")()
local env = getfenv()
InsertService:LoadAsset(456)
remote:FireServer("buy")
remote.OnServerEvent:Connect(function(player, amount) end)
remoteFunction.OnServerInvoke = function(player) return true end
TeleportService:Teleport(12345, player)
part:SetNetworkOwner(nil)
local store = DataStoreService:GetDataStore("player-data")
store:SetAsync(key, value)
MarketplaceService:PromptProductPurchase(player, 123)
MarketplaceService.ProcessReceipt = function(info) end
while true do print("loop") end
RunService.Heartbeat:Connect(function() end)
task.spawn(function() print("background") end)
"""
        stage = self.vs.create_stage("Security audit draft", services={
            "Workspace": {"properties": {}, "children": []},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "ServerAudit", "className": "Script", "source": source,
            }]},
            "StarterPlayer": {"properties": {}, "children": [{
                "name": "ClientAudit", "className": "LocalScript", "source": "remote:FireServer('request')",
            }]},
        })
        stage_id = stage["stageId"]
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "security_audit"}))
        self.assertIn("security_audit", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("between 1 and 30", validate_action_arguments("virtual_studio", {
            "action": "security_audit", "stageId": stage_id, "timeBudgetSeconds": 31,
        }))
        self.assertIn("between 0 and 100000", validate_action_arguments("virtual_studio", {
            "action": "security_audit", "stageId": stage_id, "cursor": True,
        }))

        result = execute_tool(None, "virtual_studio", {
            "action": "security_audit", "stageId": stage_id, "limit": 200,
        })
        self.assertEqual(result["summary"]["rulesRun"], 20)
        self.assertEqual(len(result["rules"]), 20)
        codes = {finding["code"] for finding in result["findings"]}
        expected_codes = {
            "DYNAMIC_CODE_EXECUTION", "NUMERIC_ASSET_REQUIRE", "DYNAMIC_ENVIRONMENT_ACCESS",
            "HARDCODED_CREDENTIAL_ASSIGNMENT", "INSECURE_HTTP_URL", "HTTP_SERVICE_REQUEST",
            "INSERT_SERVICE_LOAD_ASSET", "CLIENT_REMOTE_REQUEST", "SERVER_REMOTE_EVENT_HANDLER",
            "SERVER_REMOTE_FUNCTION_HANDLER", "TELEPORT_SERVICE_CALL", "NETWORK_OWNERSHIP_OVERRIDE",
            "DATASTORE_SERVICE_ACCESS", "DATASTORE_WRITE_WITHOUT_PCALL", "PURCHASE_PROMPT",
            "RECEIPT_HANDLER", "UNBOUNDED_LOOP_NO_YIELD", "FRAME_EVENT_HANDLER",
            "BACKGROUND_TASK_CREATION", "TODO_FIXME_MARKER",
        }
        self.assertEqual(codes, expected_codes)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["passed"])
        self.assertTrue(all(row["sourceSha256"] and row["line"] >= 1 for row in result["findings"]))
        self.assertNotIn("0123456789abcdef-secret", json.dumps(result))
        self.assertNotIn("print(1)", json.dumps(result))
        page = execute_tool(None, "virtual_studio", {
            "action": "security_audit", "stageId": stage_id, "limit": 1,
        })
        self.assertEqual(page["summary"]["returned"], 1)
        self.assertEqual(page["summary"]["nextCursor"], 1)
        inspector = MCPDispatcher(BridgeClient(read_only=True))
        self.assertFalse(inspector._invoke_tool("virtual_studio", {
            "action": "security_audit", "stageId": stage_id, "limit": 1,
        })["isError"])

    def test_virtual_studio_diff_is_read_only_bounded_and_source_redacted(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        baseline = self.vs.create_stage("Baseline draft", services={
            "Workspace": {"properties": {"Gravity": 196.2}, "children": [
                {"name": "Twin", "className": "Part", "properties": {"Position": [0, 0, 0]}},
                {"name": "Twin", "className": "Part", "properties": {"Value": 2}},
                {"name": "Old", "className": "Folder"},
            ]},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "ModuleScript", "source": "return 'source-marker-base'",
            }]},
        })
        target = self.vs.create_stage("Target draft", services={
            "Workspace": {"properties": {"Gravity": 200}, "children": [
                {"name": "Twin", "className": "Part", "properties": {"Position": [1, 0, 0]}},
                {"name": "Twin", "className": "Part", "properties": {"Value": 3}},
                {"name": "New", "className": "Folder"},
            ]},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "ModuleScript", "source": "return 'source-marker-target'",
            }]},
        })
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "diff"}))
        self.assertIn("diff", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("baseStageId", TOOL_MAP["virtual_studio"]["inputSchema"]["properties"])
        self.assertIn("baseStageId", validate_action_arguments("virtual_studio", {
            "action": "diff", "stageId": target["stageId"],
        }))
        self.assertIn("between 1 and 200", validate_action_arguments("virtual_studio", {
            "action": "diff", "stageId": target["stageId"],
            "baseStageId": baseline["stageId"], "limit": 0,
        }))

        args = {"action": "diff", "stageId": target["stageId"],
                "baseStageId": baseline["stageId"], "limit": 1}
        bounded = execute_tool(None, "virtual_studio", args)
        inspector = MCPDispatcher(BridgeClient(read_only=True))
        inspector_diff = inspector._invoke_tool("virtual_studio", args)
        self.assertFalse(inspector_diff["isError"])
        self.assertEqual(bounded["summary"]["returned"], 1)
        self.assertTrue(bounded["summary"]["truncated"])
        self.assertGreater(bounded["summary"]["totalChanges"], 1)
        self.assertGreaterEqual(bounded["summary"]["addedInstances"], 1)
        self.assertGreaterEqual(bounded["summary"]["removedInstances"], 1)

        complete = execute_tool(None, "virtual_studio", {**args, "limit": 200})
        self.assertFalse(complete["summary"]["truncated"])
        self.assertEqual(complete["base"]["stageId"], baseline["stageId"])
        self.assertEqual(complete["target"]["stageId"], target["stageId"])
        self.assertTrue(any("externally modified on disk" in warning for warning in complete["warnings"]))
        twin_two = next(row for row in complete["changes"] if row["path"] == "/Workspace/Twin[2]")
        self.assertIn('properties["Value"]', twin_two["fieldsChanged"])
        self.assertTrue(any(row["path"] == "/Workspace/Old[1]" and row["change"] == "removed"
                            for row in complete["changes"]))
        self.assertTrue(any(row["path"] == "/Workspace/New[1]" and row["change"] == "added"
                            for row in complete["changes"]))
        source_change = next(row for row in complete["changes"] if row["path"] == "/ServerScriptService/Main[1]")
        source_field = next(field for field in source_change["fieldChanges"] if field["field"] == "source")
        self.assertNotEqual(source_field["beforeSha256"], source_field["afterSha256"])
        self.assertFalse(source_field["sourceContentReturned"])
        encoded = json.dumps(complete)
        self.assertNotIn("source-marker-base", encoded)
        self.assertNotIn("source-marker-target", encoded)
        self.assertNotIn("beforeValue", encoded)

        with_values = execute_tool(None, "virtual_studio", {**args, "includeValues": True, "limit": 200})
        twin_one = next(row for row in with_values["changes"] if row["path"] == "/Workspace/Twin[1]")
        position = next(field for field in twin_one["fieldChanges"] if field["field"] == 'properties["Position"]')
        self.assertEqual(position["beforeValue"], [0, 0, 0])
        self.assertEqual(position["afterValue"], [1, 0, 0])
        with_values_source = next(row for row in with_values["changes"]
                                  if row["path"] == "/ServerScriptService/Main[1]")
        source_field = next(field for field in with_values_source["fieldChanges"] if field["field"] == "source")
        self.assertNotIn("beforeValue", source_field)
        self.assertNotIn("source-marker-target", json.dumps(with_values))

    def test_virtual_studio_normalizes_structured_properties_and_exports_sources(self):
        from rbxmx_pipeline import parse_rbxlx_place

        tree = self.workspace_tree([{
            "name": "SharedLogic", "className": "ModuleScript",
            "source": "return { ready = true }",
            "properties": {"Archivable": True},
        }])
        tree["structuredProperties"] = {"Gravity": 150.0}
        tree["children"][0]["structuredProperties"] = {"Transparency": 0.0}
        normalized = self.vs.normalize_services(tree=tree)
        self.assertEqual(normalized["Workspace"]["properties"]["Gravity"], 150.0)
        self.assertTrue(normalized["Workspace"]["children"][0]["properties"]["Anchored"])
        self.assertEqual(normalized["Workspace"]["children"][0]["properties"]["Transparency"], 0.0)

        created = self.vs.create_stage("Studio draft", tree=tree)
        stage_id = created["stageId"]
        hidden = self.vs.inspect_stage(stage_id)
        visible = self.vs.inspect_stage(stage_id, include_source=True)
        nodes = visible["services"]["Workspace"]["children"]
        script = next(node for node in nodes if node["className"] == "ModuleScript")
        self.assertNotIn("source", next(node for node in hidden["services"]["Workspace"]["children"] if node["className"] == "ModuleScript"))
        self.assertEqual(script["source"], "return { ready = true }")

        output = self.temp_dir.name + "/exported.rbxlx"
        exported = self.vs.export_stage(stage_id, output_file=output)
        self.assertTrue(exported["ok"])
        self.assertEqual(exported["artifactSha256"], hashlib.sha256(Path(output).read_bytes()).hexdigest())
        exported_services, _ = parse_rbxlx_place(Path(output).read_text(encoding="utf-8"))
        self.assertEqual(exported_services["Workspace"]["properties"]["Gravity"], 150.0)
        exported_script = next(node for node in exported_services["Workspace"]["children"] if node["className"] == "ModuleScript")
        self.assertEqual(exported_script["source"], "return { ready = true }")

        png, meta = self.vs.render_stage(stage_id, width=320, height=200, quality="draft")
        self.assertEqual(decode_png_rgba(png)[:2], (320, 200))
        self.assertEqual((meta["internalWidth"], meta["internalHeight"]), (160, 100))
        self.assertEqual(meta["source"], "virtual_stage")

    def test_virtual_studio_preflight_update_invalidates_receipts_and_gates_publish(self):
        services = {
            "Workspace": {"properties": {}, "children": []},
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "Main", "className": "ModuleScript", "source": "return { ok = true }",
            }]},
        }
        created = self.vs.create_stage("Revision test", services=services)
        stage_id = created["stageId"]
        simulated = self.vs.simulate_stage(stage_id, luau_check=lambda source, filename: {
            "syntaxOk": True, "undefinedGlobals": [], "checksPerformed": {"syntax": True},
            "backend": "test-parser", "compileErrors": [],
        })
        self.assertTrue(simulated["simulation"]["passed"])
        expected_hash = simulated["contentHash"]
        self.assertEqual(self.vs.publish_preflight(stage_id, expected_hash, True)["stageId"], stage_id)
        with self.assertRaisesRegex(ValueError, "confirmPublish"):
            self.vs.publish_preflight(stage_id, expected_hash, False)

        revised = dict(services)
        revised["ServerScriptService"] = {"properties": {}, "children": [{
            "name": "Main", "className": "ModuleScript", "source": "return { ok = false }",
        }]}
        updated = self.vs.update_stage(stage_id, services=revised)
        self.assertTrue(updated["changed"])
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["simulationStatus"], "not_run")
        self.assertFalse(updated["exported"])
        with self.assertRaisesRegex(ValueError, "passing virtual_studio simulation"):
            self.vs.publish_preflight(stage_id, updated["contentHash"], True)

        fresh = self.vs.simulate_stage(stage_id, luau_check=lambda source, filename: {
            "syntaxOk": True, "undefinedGlobals": [], "checksPerformed": {"syntax": True},
            "backend": "test-parser", "compileErrors": [],
        })
        self.assertTrue(fresh["simulation"]["passed"])
        self.assertEqual(self.vs.publish_preflight(stage_id, fresh["contentHash"], True)["stageId"], stage_id)
        with self.assertRaisesRegex(ValueError, "changed since review"):
            self.vs.publish_preflight(stage_id, expected_hash, True)

    def test_open_cloud_upload_stops_before_cloud_without_a_fresh_passing_receipt(self):
        from mcp_core import publish_staged_place_helper

        created = self.vs.create_stage("Unreviewed upload", tree=self.workspace_tree())
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "synthetic-test-key"}):
            with mock.patch("mcp_core.open_cloud_action_helper") as cloud_upload:
                with self.assertRaisesRegex(ValueError, "passing virtual_studio simulation"):
                    publish_staged_place_helper({
                        "stageId": created["stageId"],
                        "expectedHash": created["contentHash"],
                        "universeId": 1,
                        "placeId": 2,
                        "confirmPublish": True,
                    })
                cloud_upload.assert_not_called()

    def test_open_cloud_action_rejects_a_changed_place_file_before_network(self):
        from mcp_core import open_cloud_action_helper

        place_file = Path(self.temp_dir.name) / "place.rbxlx"
        place_file.write_bytes(b"<roblox version='4'></roblox>")
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "synthetic-test-key"}):
            with mock.patch("urllib.request.urlopen") as cloud_upload:
                with self.assertRaisesRegex(ValueError, "SHA-256 changed"):
                    open_cloud_action_helper({
                        "action": "publish_place", "universeId": 1, "placeId": 2,
                        "placeFile": str(place_file), "expectedSha256": "0" * 64,
                    })
                cloud_upload.assert_not_called()

    def test_staged_publish_revalidates_stage_if_it_changes_after_export(self):
        from mcp_core import publish_staged_place_helper

        created = self.vs.create_stage("Late stage update", tree=self.workspace_tree())
        stage_id = created["stageId"]
        self.vs.simulate_stage(stage_id)
        original_export = self.vs.export_stage

        def export_then_update(requested_stage_id, **kwargs):
            exported = original_export(requested_stage_id, **kwargs)
            changed_tree = self.workspace_tree([{
                "name": "ConcurrentEdit", "className": "Part", "properties": {
                    "Size": [2, 2, 2], "Position": [4, 2, 0], "Anchored": True,
                },
            }])
            self.vs.update_stage(stage_id, tree=changed_tree)
            return exported

        args = {
            "stageId": stage_id, "expectedHash": created["contentHash"],
            "universeId": 1, "placeId": 2, "confirmPublish": True,
        }
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "synthetic-test-key"}):
            with mock.patch.object(self.vs, "export_stage", side_effect=export_then_update):
                with mock.patch("mcp_core.open_cloud_action_helper") as cloud_upload:
                    with self.assertRaisesRegex(ValueError, "stage content changed since review"):
                        publish_staged_place_helper(args)
                    cloud_upload.assert_not_called()

    def test_staged_publish_refuses_artifact_tampering_after_export(self):
        from mcp_core import publish_staged_place_helper

        created = self.vs.create_stage("Tampered export", tree=self.workspace_tree())
        self.vs.simulate_stage(created["stageId"])
        original_export = self.vs.export_stage

        def export_then_tamper(stage_id, **kwargs):
            exported = original_export(stage_id, **kwargs)
            Path(exported["outputFile"]).write_bytes(b"not the serialized place")
            return exported

        args = {
            "stageId": created["stageId"], "expectedHash": created["contentHash"],
            "universeId": 1, "placeId": 2, "confirmPublish": True,
        }
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "synthetic-test-key"}):
            with mock.patch.object(self.vs, "export_stage", side_effect=export_then_tamper):
                with mock.patch("mcp_core.open_cloud_action_helper") as cloud_upload:
                    with self.assertRaisesRegex(ValueError, "artifact changed after serialization"):
                        publish_staged_place_helper(args)
                    cloud_upload.assert_not_called()

    def test_staged_publish_upload_uses_hashed_bytes_after_later_edits(self):
        from mcp_core import publish_staged_place_helper

        created = self.vs.create_stage("Pinned upload", tree=self.workspace_tree())
        stage_id = created["stageId"]
        self.vs.simulate_stage(stage_id)
        expected_hash = created["contentHash"]
        artifact_path_prefix = f"{stage_id}-{expected_hash}-"
        response = mock.MagicMock()
        response.status = 201
        response.read.return_value = b'{"versionNumber":7}'
        response.__enter__.return_value = response
        requests = []

        def change_stage_and_artifact_before_network(request, timeout=30):
            requests.append(request)
            artifact_path = next(self.vs._state_root().glob(artifact_path_prefix + "*.rbxlx"))
            artifact_path.write_bytes(b"changed on disk after the upload bytes were captured")
            changed_tree = self.workspace_tree([{
                "name": "EditedDuringUpload", "className": "Part", "properties": {
                    "Size": [3, 3, 3], "Position": [-4, 2, 0], "Anchored": True,
                },
            }])
            self.vs.update_stage(stage_id, tree=changed_tree)
            return response

        args = {
            "stageId": stage_id, "expectedHash": expected_hash,
            "universeId": 1, "placeId": 2, "confirmPublish": True,
        }
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "synthetic-test-key"}):
            with mock.patch("urllib.request.urlopen", side_effect=change_stage_and_artifact_before_network):
                published = publish_staged_place_helper(args)

        self.assertTrue(published["ok"])
        self.assertEqual(published["contentHash"], expected_hash)
        self.assertNotEqual(self.vs.inspect_stage(stage_id)["contentHash"], expected_hash)
        self.assertEqual(len(requests), 1)
        self.assertEqual(hashlib.sha256(requests[0].data).hexdigest(), published["artifact"]["sha256"])
        self.assertEqual(published["artifact"]["bytes"], len(requests[0].data))

    def test_tree_update_replaces_workspace_and_preserves_other_services(self):
        services = {
            "Workspace": self.workspace_tree(),
            "ServerScriptService": {"properties": {}, "children": [{
                "name": "KeepMe", "className": "ModuleScript", "source": "return true",
            }]},
        }
        created = self.vs.create_stage("Workspace-only update", services=services)
        revised_tree = {
            "name": "Workspace", "className": "Workspace", "children": [{
                "name": "UpdatedPart", "className": "Part", "properties": {"Anchored": True},
            }],
        }
        updated = self.vs.update_stage(created["stageId"], tree=revised_tree)
        self.assertTrue(updated["changed"])
        inspected = self.vs.inspect_stage(created["stageId"], include_source=True)
        self.assertIn("KeepMe", [node["name"] for node in inspected["services"]["ServerScriptService"]["children"]])
        workspace_names = [node["name"] for node in inspected["services"]["Workspace"]["children"]]
        self.assertIn("UpdatedPart", workspace_names)
        self.assertNotIn("Baseplate", workspace_names)

    def test_virtual_studio_external_content_change_invalidates_persisted_receipts(self):
        import json

        created = self.vs.create_stage("Tamper check", tree=self.workspace_tree())
        stage_id = created["stageId"]
        simulated = self.vs.simulate_stage(stage_id)
        self.assertTrue(simulated["simulation"]["passed"])
        self.vs.export_stage(stage_id)
        path = self.vs._stage_path(stage_id)
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["services"]["Workspace"]["children"].append({
            "name": "Extra", "className": "Folder", "children": [],
        })
        path.write_text(json.dumps(stored), encoding="utf-8")
        inspected = self.vs.inspect_stage(stage_id)
        self.assertNotEqual(inspected["contentHash"], simulated["contentHash"])
        self.assertEqual(inspected["simulationStatus"], "not_run")
        self.assertFalse(inspected["exported"])

    def test_virtual_studio_mcp_and_dashboard_surfaces_are_registered(self):
        from mcp_core import (CONFIRM_GATED_TOOLS, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        self.assertTrue({"build_rig_animation", "virtual_studio", "publish_staged_place"}.issubset(TOOL_MAP))
        self.assertIn("publish_staged_place", CONFIRM_GATED_TOOLS)
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "render"}))
        self.assertTrue(is_tool_call_read_only("virtual_studio", {"action": "list"}))
        self.assertFalse(is_tool_call_read_only("virtual_studio", {"action": "update"}))
        self.assertTrue(validate_action_arguments("virtual_studio", {
            "action": "create", "name": "array tree", "tree": [],
        }) == "")
        self.assertTrue(validate_action_arguments("publish_staged_place", {
            "stageId": "draft_123", "expectedHash": "a" * 64, "universeId": 1,
            "placeId": 2, "confirmPublish": False,
        }))

        created = execute_tool(None, "virtual_studio", {
            "action": "create", "name": "MCP dispatch", "tree": self.workspace_tree(),
        })
        self.assertTrue(created["ok"])
        self.assertEqual(created["stageId"], self.vs.list_stages()["stages"][0]["stageId"])
        from server import STATIC_DIR
        self.assertIn("tab-virtual", (STATIC_DIR / "index.html").read_text(encoding="utf-8"))
        script = (STATIC_DIR / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("function buildAnimationClip", script)
        self.assertIn("function publishVirtualStage", script)
        self.assertIn("service: 'Workspace', includeSource: true", script)
        self.assertIn("ACTIVE_VIRTUAL_EDITOR_STAGE === stageId", script)
        self.assertIn("ACTIVE_VIRTUAL_EDITOR_HASH === selectedStage.contentHash", script)
        self.assertIn("id=\"vs-base-stage\"", (STATIC_DIR / "index.html").read_text(encoding="utf-8"))
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-act="diffVirtualStages"', index_html)
        self.assertIn('data-act="cloneVirtualStage"', index_html)
        self.assertIn('data-act="restoreVirtualStage"', index_html)
        self.assertIn('data-act="manifestVirtualStage"', index_html)
        self.assertIn('data-act="verifyExportVirtualStage"', index_html)
        self.assertIn('data-act="inventoryVirtualScripts"', index_html)
        self.assertIn('data-act="auditVirtualAssets"', index_html)
        self.assertIn('data-act="auditVirtualSecurity"', index_html)
        self.assertIn('data-act="saveManifestVirtualStage"', index_html)
        self.assertIn('data-act="verifyManifestVirtualStage"', index_html)
        self.assertIn("async function diffVirtualStages()", script)
        self.assertIn("action: 'diff', baseStageId, stageId", script)
        self.assertIn("expectedBaseHash: reviewed.baseHash", script)
        self.assertIn("Compare these exact drafts first", script)
        self.assertIn("rememberToolConfirmation(sel, parsed, res)", script)


class TestLuauModuleGraphAudit(unittest.TestCase):
    def test_local_module_graph_redacts_source_resolves_paths_and_reports_cycles(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only, validate_action_arguments)

        with tempfile.TemporaryDirectory(prefix="arena-luau-graph-") as temp_dir:
            root = Path(temp_dir) / "project"
            root.mkdir()
            sources = {
                "Main.server.lua": """-- graph-source-secret
local core = require(script.Parent:WaitForChild("Core"))
local missing = require(script.Parent.DoesNotExist)
local twin = require(script.Parent.Twin)
local external = require(123456)
local dynamic = require(moduleName)
local folder = require(script.Parent.EmptyFolder)
""",
                "Core.lua": "local util = require(script.Parent.Util)\nreturn util",
                "Util.lua": "return true",
                "A.lua": "return require(script.Parent.B)",
                "B.lua": "return require(script.Parent.A)",
                "Twin.lua": "return 1",
                "Twin.luau": "return 2",
                "Nested/init.lua": "return require(script.Parent.Util)",
                "EmptyFolder/Child.lua": "return true",
            }
            for relative, source in sources.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")

            self.assertIn("audit_luau_module_graph", TOOL_MAP)
            self.assertTrue(is_tool_call_read_only("audit_luau_module_graph", {}))
            schema = TOOL_MAP["audit_luau_module_graph"]["inputSchema"]
            self.assertIn("localDir", schema["required"])
            self.assertIn("between 1 and 1000", validate_action_arguments(
                "audit_luau_module_graph", {"localDir": str(root), "maxFiles": 1001}))
            self.assertIn("between 1 and 30", validate_action_arguments(
                "audit_luau_module_graph", {"localDir": str(root), "timeBudgetSeconds": 31}))
            self.assertIn("finite number", validate_action_arguments(
                "audit_luau_module_graph", {"localDir": str(root), "timeBudgetSeconds": 10 ** 1000}))
            self.assertIn("between 0 and 100000", validate_action_arguments(
                "audit_luau_module_graph", {"localDir": str(root), "cursor": True}))

            first = execute_tool(None, "audit_luau_module_graph", {
                "localDir": str(root), "cursor": 0, "limit": 3,
            })
            second = execute_tool(None, "audit_luau_module_graph", {
                "localDir": str(root), "cursor": 3, "limit": 50,
            })
            self.assertTrue(first["coverage"]["complete"])
            self.assertEqual(first["coverage"]["filesScanned"], 9)
            self.assertEqual(first["coverage"]["moduleScripts"], 8)
            self.assertEqual(first["summary"]["totalRequires"], 10)
            self.assertEqual({key: first["summary"][key] for key in (
                "resolved", "ambiguous", "unresolved", "not_module", "external", "dynamic",
            )}, {"resolved": 5, "ambiguous": 1, "unresolved": 1,
                "not_module": 1, "external": 1, "dynamic": 1})
            self.assertEqual(first["summary"]["moduleCycles"], 1)
            self.assertEqual(first["summary"]["nextCursor"], 3)
            self.assertIsNone(second["summary"]["nextCursor"])
            references = first["dependencies"] + second["dependencies"]
            self.assertEqual(len(references), 10)
            self.assertTrue(all(row["line"] >= 1 and row["column"] >= 1 for row in references))
            resolved_paths = {row["targetPath"] for row in references if row["status"] == "resolved"}
            self.assertEqual(resolved_paths, {"Core.lua", "Util.lua", "A.lua", "B.lua"})
            self.assertTrue(any(row["callerPath"] == "Nested/init.lua" and row["status"] == "resolved"
                                for row in references))
            self.assertEqual(first["cycles"][0]["members"], ["A.lua", "B.lua"])
            serialized = json.dumps([first, second])
            self.assertNotIn("graph-source-secret", serialized)
            self.assertNotIn("return require", serialized)
            self.assertNotIn(str(root), serialized)

            inspector = MCPDispatcher(BridgeClient(read_only=True))
            self.assertFalse(inspector._invoke_tool("audit_luau_module_graph", {
                "localDir": str(root), "limit": 2,
            })["isError"])

    def test_local_module_graph_skips_symlinks_and_refuses_file_as_root(self):
        from mcp_core import execute_tool, validate_action_arguments

        with tempfile.TemporaryDirectory(prefix="arena-luau-graph-safe-") as temp_dir:
            parent = Path(temp_dir)
            root = parent / "project"
            root.mkdir()
            outside = parent / "outside.lua"
            outside.write_text("return 'must-not-be-read'", encoding="utf-8")
            try:
                (root / "linked.lua").symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink test unavailable: {exc}")

            error = validate_action_arguments("audit_luau_module_graph", {
                "localDir": str(outside),
            })
            self.assertIn("existing directory", error)
            result = execute_tool(None, "audit_luau_module_graph", {"localDir": str(root)})
            self.assertEqual(result["coverage"]["skippedSymlinks"], 1)
            self.assertFalse(result["coverage"]["complete"])
            self.assertNotIn("must-not-be-read", json.dumps(result))
            self.assertNotIn(str(parent), json.dumps(result))

    def test_local_module_graph_enforces_file_and_reference_caps(self):
        from mcp_core import execute_tool
        import luau_dependency_auditor

        with tempfile.TemporaryDirectory(prefix="arena-luau-graph-bounds-") as temp_dir:
            root = Path(temp_dir)
            files_dir = root / "files"
            files_dir.mkdir()
            (files_dir / "A.lua").write_text("return true", encoding="utf-8")
            (files_dir / "B.lua").write_text("return true", encoding="utf-8")
            file_capped = execute_tool(None, "audit_luau_module_graph", {
                "localDir": str(files_dir), "maxFiles": 1,
            })
            self.assertFalse(file_capped["coverage"]["complete"])
            self.assertEqual(file_capped["coverage"]["truncatedReason"], "file_limit")
            self.assertEqual(file_capped["coverage"]["filesSelected"], 1)

            entry_limited_dir = root / "entry-limited"
            entry_limited_dir.mkdir()
            (entry_limited_dir / "A.lua").write_text("return true", encoding="utf-8")
            (entry_limited_dir / "B.lua").write_text("return false", encoding="utf-8")
            with mock.patch.object(luau_dependency_auditor, "MAX_DISCOVERY_ENTRIES", 1):
                entry_limited = execute_tool(None, "audit_luau_module_graph", {
                    "localDir": str(entry_limited_dir),
                })
            self.assertFalse(entry_limited["coverage"]["complete"])
            self.assertEqual(entry_limited["coverage"]["directoryEntriesVisited"], 1)
            self.assertEqual(entry_limited["coverage"]["truncatedReason"], "entry_limit")

            directory_limited_root = root / "directory-limited"
            (directory_limited_root / "Nested").mkdir(parents=True)
            (directory_limited_root / "Nested" / "Child.lua").write_text("return true", encoding="utf-8")
            with mock.patch.object(luau_dependency_auditor, "MAX_DISCOVERY_DIRECTORIES", 1):
                directory_limited = execute_tool(None, "audit_luau_module_graph", {
                    "localDir": str(directory_limited_root),
                })
            self.assertFalse(directory_limited["coverage"]["complete"])
            self.assertEqual(directory_limited["coverage"]["truncatedReason"], "directory_limit")

            oversize_dir = root / "oversize"
            oversize_dir.mkdir()
            (oversize_dir / "TooLarge.lua").write_bytes(
                b"-" * (luau_dependency_auditor.MAX_SINGLE_SOURCE_BYTES + 1))
            oversize = execute_tool(None, "audit_luau_module_graph", {
                "localDir": str(oversize_dir),
            })
            self.assertFalse(oversize["coverage"]["complete"])
            self.assertEqual(oversize["coverage"]["oversizeFiles"], 1)
            self.assertEqual(oversize["coverage"]["truncatedReason"], "file_size_limit")

            source_budget_dir = root / "source-budget"
            source_budget_dir.mkdir()
            (source_budget_dir / "A.lua").write_bytes(b"a" * 20)
            (source_budget_dir / "B.lua").write_bytes(b"b" * 20)
            with mock.patch.object(luau_dependency_auditor, "MAX_SOURCE_BYTES", 30):
                source_limited = execute_tool(None, "audit_luau_module_graph", {
                    "localDir": str(source_budget_dir),
                })
            self.assertFalse(source_limited["coverage"]["complete"])
            self.assertEqual(source_limited["coverage"]["sourceBytes"], 20)
            self.assertEqual(source_limited["coverage"]["truncatedReason"], "source_byte_budget")

            flood_dir = root / "flood"
            flood_dir.mkdir()
            (flood_dir / "ManyRequires.lua").write_text(
                ("require(moduleName)" + chr(10)) * (luau_dependency_auditor.MAX_DEPENDENCY_REFERENCES + 1),
                encoding="utf-8",
            )
            flood = execute_tool(None, "audit_luau_module_graph", {
                "localDir": str(flood_dir), "limit": 1,
            })
            self.assertEqual(flood["summary"]["totalRequires"],
                             luau_dependency_auditor.MAX_DEPENDENCY_REFERENCES)
            self.assertEqual(flood["coverage"]["truncatedReason"], "reference_limit")
            self.assertFalse(flood["coverage"]["complete"])


class TestLuauApiCompatibilityAudit(unittest.TestCase):
    def test_curated_api_migrations_ignore_comments_and_strings_and_redact_source(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only)

        with tempfile.TemporaryDirectory(prefix="arena-luau-api-") as temp_dir:
            root = Path(temp_dir) / "project"
            root.mkdir()
            source = """-- wait(1) and workspace:FindPartOnRay(ray)
local quoted = "tick() BodyVelocity"
task.wait(1); task.spawn(function() end); task.delay(1, function() end)
local oldWait = wait(0.1)
spawn(run)
local startedAt = tick()
model:SetPrimaryPartCFrame(CFrame.new())
local cframe = model:GetPrimaryPartCFrame()
local hit = workspace:FindPartOnRay(ray)
local parts = workspace:FindPartsInRegion3(region)
params.FilterType = Enum.RaycastFilterType.Blacklist
local mover = Instance.new("BodyVelocity")
"""
            (root / "Legacy.server.lua").write_text(source, encoding="utf-8")

            self.assertIn("audit_luau_api_compatibility", TOOL_MAP)
            self.assertTrue(is_tool_call_read_only("audit_luau_api_compatibility", {}))
            self.assertIn("localDir", TOOL_MAP["audit_luau_api_compatibility"]["inputSchema"]["required"])
            result = execute_tool(None, "audit_luau_api_compatibility", {"localDir": str(root)})
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["summary"]["totalFindings"], 9)
            self.assertEqual({finding["ruleId"] for finding in result["findings"]}, {
                "RBXAPI001", "RBXAPI002", "RBXAPI004", "RBXAPI005", "RBXAPI006",
                "RBXAPI007", "RBXAPI008", "RBXAPI009", "RBXAPI011",
            })
            self.assertFalse(any(finding["api"] in ("task.wait()", "task.spawn()", "task.delay()")
                                 for finding in result["findings"]))
            self.assertEqual({finding["path"] for finding in result["findings"]}, {"Legacy.server.lua"})
            serialized = json.dumps(result)
            self.assertNotIn("local oldWait", serialized)
            self.assertNotIn(str(root), serialized)
            inspector = MCPDispatcher(BridgeClient(read_only=True))
            self.assertFalse(inspector._invoke_tool("audit_luau_api_compatibility", {
                "localDir": str(root), "limit": 5,
            })["isError"])

    def test_pagination_and_input_bounds(self):
        from mcp_core import execute_tool, validate_action_arguments

        with tempfile.TemporaryDirectory(prefix="arena-luau-api-pages-") as temp_dir:
            root = Path(temp_dir)
            (root / "Calls.luau").write_text("wait()\nspawn(run)\ntick()\n", encoding="utf-8")
            first = execute_tool(None, "audit_luau_api_compatibility", {
                "localDir": str(root), "limit": 2,
            })
            second = execute_tool(None, "audit_luau_api_compatibility", {
                "localDir": str(root), "cursor": 2, "limit": 2,
            })
            self.assertEqual(first["summary"]["totalFindings"], 3)
            self.assertEqual(first["summary"]["nextCursor"], 2)
            self.assertIsNone(second["summary"]["nextCursor"])
            self.assertEqual(len(first["findings"] + second["findings"]), 3)
            self.assertIn("between 1 and 1000", validate_action_arguments(
                "audit_luau_api_compatibility", {"localDir": str(root), "maxFiles": 1001}))
            self.assertIn("between 0 and 100000", validate_action_arguments(
                "audit_luau_api_compatibility", {"localDir": str(root), "cursor": True}))
            self.assertIn("between 1 and 200", validate_action_arguments(
                "audit_luau_api_compatibility", {"localDir": str(root), "limit": 201}))
            self.assertIn("finite number", validate_action_arguments(
                "audit_luau_api_compatibility", {"localDir": str(root), "timeBudgetSeconds": 10 ** 1000}))

    def test_local_api_audit_enforces_file_byte_finding_and_symlink_bounds(self):
        from mcp_core import execute_tool
        import luau_api_auditor

        with tempfile.TemporaryDirectory(prefix="arena-luau-api-bounds-") as temp_dir:
            parent = Path(temp_dir)
            file_root = parent / "files"
            file_root.mkdir()
            (file_root / "A.lua").write_text("wait()", encoding="utf-8")
            (file_root / "B.lua").write_text("spawn(run)", encoding="utf-8")
            file_limited = execute_tool(None, "audit_luau_api_compatibility", {
                "localDir": str(file_root), "maxFiles": 1,
            })
            self.assertFalse(file_limited["coverage"]["complete"])
            self.assertEqual(file_limited["coverage"]["truncatedReason"], "file_limit")

            oversize_root = parent / "oversize"
            oversize_root.mkdir()
            (oversize_root / "TooLarge.lua").write_bytes(
                b"x" * (luau_api_auditor.MAX_SINGLE_SOURCE_BYTES + 1))
            oversize = execute_tool(None, "audit_luau_api_compatibility", {
                "localDir": str(oversize_root),
            })
            self.assertEqual(oversize["coverage"]["oversizeFiles"], 1)
            self.assertEqual(oversize["coverage"]["truncatedReason"], "file_size_limit")

            source_root = parent / "source-cap"
            source_root.mkdir()
            (source_root / "A.lua").write_bytes(b"a" * 20)
            (source_root / "B.lua").write_bytes(b"b" * 20)
            with mock.patch.object(luau_api_auditor, "MAX_SOURCE_BYTES", 30):
                source_limited = execute_tool(None, "audit_luau_api_compatibility", {
                    "localDir": str(source_root),
                })
            self.assertEqual(source_limited["coverage"]["sourceBytes"], 20)
            self.assertEqual(source_limited["coverage"]["truncatedReason"], "source_byte_budget")

            flood_root = parent / "findings"
            flood_root.mkdir()
            (flood_root / "Calls.lua").write_text("wait()\nspawn(run)\ntick()\n", encoding="utf-8")
            with mock.patch.object(luau_api_auditor, "MAX_FINDINGS", 2):
                finding_limited = execute_tool(None, "audit_luau_api_compatibility", {
                    "localDir": str(flood_root),
                })
            self.assertEqual(finding_limited["summary"]["totalFindings"], 2)
            self.assertEqual(finding_limited["coverage"]["truncatedReason"], "finding_limit")

            symlink_root = parent / "symlink"
            symlink_root.mkdir()
            outside = parent / "outside.lua"
            outside.write_text("wait()", encoding="utf-8")
            try:
                (symlink_root / "linked.lua").symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink test unavailable: {exc}")
            symlink_result = execute_tool(None, "audit_luau_api_compatibility", {
                "localDir": str(symlink_root),
            })
            self.assertEqual(symlink_result["coverage"]["skippedSymlinks"], 1)
            self.assertFalse(symlink_result["coverage"]["complete"])
            self.assertEqual(symlink_result["summary"]["totalFindings"], 0)


class TestWavQualityAudit(unittest.TestCase):
    @staticmethod
    def _write_pcm_wav(path, samples, sample_rate=1000):
        import struct
        import wave

        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            output.writeframes(struct.pack("<" + "h" * len(samples), *samples))

    def test_pcm_metrics_flag_quality_issues_without_returning_audio(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only)

        with tempfile.TemporaryDirectory(prefix="arena-wav-quality-") as temp_dir:
            root = Path(temp_dir)
            samples = [0] * 30 + [32767, -32768] * 20 + [0] * 30
            self._write_pcm_wav(root / "clip.wav", samples)
            self.assertIn("audit_wav_quality", TOOL_MAP)
            self.assertTrue(is_tool_call_read_only("audit_wav_quality", {}))
            result = execute_tool(None, "audit_wav_quality", {
                "localDir": str(root), "maxEdgeSilenceMs": 20,
            })
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["summary"]["totalFiles"], 1)
            record = result["files"][0]
            self.assertEqual(record["path"], "clip.wav")
            self.assertEqual(record["metrics"]["peakDbFS"], 0.0)
            self.assertEqual(record["metrics"]["leadingSilenceMs"], 30.0)
            self.assertEqual(record["metrics"]["trailingSilenceMs"], 30.0)
            self.assertEqual({finding["code"] for finding in record["findings"]}, {
                "DIGITAL_CLIPPING", "EDGE_SILENCE",
            })
            serialized = json.dumps(result)
            self.assertNotIn(str(root), serialized)
            self.assertNotIn("32767", serialized)
            inspector = MCPDispatcher(BridgeClient(read_only=True))
            self.assertFalse(inspector._invoke_tool("audit_wav_quality", {
                "localDir": str(root), "limit": 1,
            })["isError"])

    def test_audio_file_pagination_and_threshold_validation(self):
        from mcp_core import execute_tool, validate_action_arguments

        with tempfile.TemporaryDirectory(prefix="arena-wav-pages-") as temp_dir:
            root = Path(temp_dir)
            self._write_pcm_wav(root / "A.wav", [0, 1000, 0])
            self._write_pcm_wav(root / "B.wav", [0, 2000, 0])
            first = execute_tool(None, "audit_wav_quality", {
                "localDir": str(root), "limit": 1,
            })
            second = execute_tool(None, "audit_wav_quality", {
                "localDir": str(root), "cursor": 1, "limit": 1,
            })
            self.assertEqual(first["summary"]["totalFiles"], 2)
            self.assertEqual(first["summary"]["nextCursor"], 1)
            self.assertIsNone(second["summary"]["nextCursor"])
            self.assertEqual([row["path"] for row in first["files"] + second["files"]], ["A.wav", "B.wav"])
            self.assertIn("between -100 and -10", validate_action_arguments(
                "audit_wav_quality", {"localDir": str(root), "silenceThresholdDbFS": -101}))
            self.assertIn("between 0 and 1", validate_action_arguments(
                "audit_wav_quality", {"localDir": str(root), "maxDcOffset": 10 ** 1000}))
            self.assertIn("between 1 and 500", validate_action_arguments(
                "audit_wav_quality", {"localDir": str(root), "maxFiles": 501}))

    def test_audio_audit_enforces_file_sample_and_symlink_bounds(self):
        from mcp_core import execute_tool
        import audio_quality_auditor

        with tempfile.TemporaryDirectory(prefix="arena-wav-bounds-") as temp_dir:
            parent = Path(temp_dir)
            file_root = parent / "file-cap"
            file_root.mkdir()
            self._write_pcm_wav(file_root / "A.wav", [0, 1000, 0])
            self._write_pcm_wav(file_root / "B.wav", [0, 2000, 0])
            file_limited = execute_tool(None, "audit_wav_quality", {
                "localDir": str(file_root), "maxFiles": 1,
            })
            self.assertFalse(file_limited["coverage"]["complete"])
            self.assertEqual(file_limited["coverage"]["truncatedReason"], "file_limit")

            oversize_root = parent / "oversize"
            oversize_root.mkdir()
            self._write_pcm_wav(oversize_root / "Large.wav", [0] * 50)
            with mock.patch.object(audio_quality_auditor, "MAX_FILE_BYTES", 10):
                oversize = execute_tool(None, "audit_wav_quality", {"localDir": str(oversize_root)})
            self.assertEqual(oversize["coverage"]["oversizeFiles"], 1)
            self.assertEqual(oversize["coverage"]["truncatedReason"], "file_size_limit")

            sample_root = parent / "sample-cap"
            sample_root.mkdir()
            self._write_pcm_wav(sample_root / "Many.wav", [0, 1000] * 30)
            with mock.patch.object(audio_quality_auditor, "MAX_SAMPLES", 10):
                sample_limited = execute_tool(None, "audit_wav_quality", {"localDir": str(sample_root)})
            self.assertEqual(sample_limited["files"][0]["status"], "partial")
            self.assertEqual(sample_limited["coverage"]["truncatedReason"], "sample_limit")

            symlink_root = parent / "symlink"
            symlink_root.mkdir()
            outside = parent / "outside.wav"
            self._write_pcm_wav(outside, [0, 1000, 0])
            try:
                (symlink_root / "linked.wav").symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink test unavailable: {exc}")
            symlink_result = execute_tool(None, "audit_wav_quality", {"localDir": str(symlink_root)})
            self.assertEqual(symlink_result["coverage"]["skippedSymlinks"], 1)
            self.assertFalse(symlink_result["coverage"]["complete"])
            self.assertEqual(symlink_result["summary"]["totalFiles"], 0)


class TestPngAssetAudit(unittest.TestCase):
    @staticmethod
    def _png_bytes(width=2, height=2, bit_depth=8, color_type=6, interlace=0,
                   filters=None, palette=None, transparency=None, split_idat=False):
        import struct
        import zlib

        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
        row_bytes = (width * channels * bit_depth + 7) // 8
        filters = filters or [0] * height
        raw = b"".join(bytes([filters[row]]) + bytes(row_bytes) for row in range(height))

        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data +
                    struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

        header = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, interlace)
        body = chunk(b"IHDR", header)
        if palette is not None:
            body += chunk(b"PLTE", palette)
        if transparency is not None:
            body += chunk(b"tRNS", transparency)
        compressed = zlib.compress(raw)
        if split_idat and len(compressed) > 1:
            midpoint = len(compressed) // 2
            body += chunk(b"IDAT", compressed[:midpoint]) + chunk(b"IDAT", compressed[midpoint:])
        else:
            body += chunk(b"IDAT", compressed)
        return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")

    def test_png_structure_metadata_thresholds_redaction_and_readonly_policy(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only)

        with tempfile.TemporaryDirectory(prefix="arena-png-audit-") as temp_dir:
            root = Path(temp_dir)
            (root / "rgba.png").write_bytes(self._png_bytes(filters=[0, 4], split_idat=True))
            self.assertIn("audit_png_assets", TOOL_MAP)
            self.assertTrue(is_tool_call_read_only("audit_png_assets", {}))
            result = execute_tool(None, "audit_png_assets", {
                "localDir": str(root), "maxDimension": 1, "maxPixels": 3,
            })
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["coverage"]["filesAnalyzed"], 1)
            metrics = result["files"][0]["metrics"]
            self.assertEqual((metrics["width"], metrics["height"], metrics["pixelCount"]), (2, 2, 4))
            self.assertEqual(metrics["colorType"], "truecolor_alpha")
            self.assertTrue(metrics["hasTransparency"])
            self.assertEqual(metrics["scanlineFilterTypes"], [0, 4])
            self.assertEqual(result["files"][0]["findings"][0]["code"], "DIMENSION_REVIEW")
            serialized = json.dumps(result)
            self.assertNotIn(str(root), serialized)
            self.assertNotIn(self._png_bytes().hex(), serialized)
            inspector = MCPDispatcher(BridgeClient(read_only=True))
            self.assertFalse(inspector._invoke_tool("audit_png_assets", {
                "localDir": str(root), "limit": 1,
            })["isError"])

    def test_png_pagination_and_corrupt_crc_are_reported_without_source_bytes(self):
        from mcp_core import execute_tool

        with tempfile.TemporaryDirectory(prefix="arena-png-pages-") as temp_dir:
            root = Path(temp_dir)
            (root / "A.png").write_bytes(self._png_bytes())
            damaged = bytearray(self._png_bytes())
            damaged[29] ^= 0x01
            (root / "B.png").write_bytes(damaged)
            first = execute_tool(None, "audit_png_assets", {"localDir": str(root), "limit": 1})
            second = execute_tool(None, "audit_png_assets", {
                "localDir": str(root), "cursor": 1, "limit": 1,
            })
            self.assertEqual(first["summary"]["totalFiles"], 2)
            self.assertEqual(first["summary"]["nextCursor"], 1)
            self.assertEqual(first["files"][0]["path"], "A.png")
            self.assertEqual(second["files"][0]["status"], "invalid")
            self.assertEqual(second["files"][0]["findings"][0]["code"], "INVALID_PNG")
            self.assertFalse(second["coverage"]["complete"])
            self.assertNotIn(str(root), json.dumps(second))

    def test_indexed_transparency_interlace_and_argument_bounds(self):
        from mcp_core import execute_tool, validate_action_arguments

        with tempfile.TemporaryDirectory(prefix="arena-png-formats-") as temp_dir:
            root = Path(temp_dir)
            (root / "indexed.png").write_bytes(self._png_bytes(
                width=2, height=1, bit_depth=1, color_type=3,
                palette=b"\x00\x00\x00\xff\xff\xff", transparency=b"\x00\xff"))
            (root / "interlaced.png").write_bytes(self._png_bytes(interlace=1))
            result = execute_tool(None, "audit_png_assets", {"localDir": str(root)})
            indexed, interlaced = result["files"]
            self.assertEqual(indexed["metrics"]["colorType"], "indexed")
            self.assertTrue(indexed["metrics"]["hasTransparency"])
            self.assertEqual(interlaced["status"], "unsupported")
            self.assertFalse(result["coverage"]["complete"])
            self.assertIn("between 1 and 16384", validate_action_arguments(
                "audit_png_assets", {"localDir": str(root), "maxDimension": 0}))
            self.assertIn("between 1 and 16777216", validate_action_arguments(
                "audit_png_assets", {"localDir": str(root), "maxPixels": True}))
            self.assertIn("between 1 and 500", validate_action_arguments(
                "audit_png_assets", {"localDir": str(root), "maxFiles": 501}))

    def test_png_audit_enforces_file_size_pixel_and_symlink_bounds(self):
        from mcp_core import execute_tool
        import png_asset_auditor

        with tempfile.TemporaryDirectory(prefix="arena-png-bounds-") as temp_dir:
            parent = Path(temp_dir)
            file_root = parent / "file-cap"
            file_root.mkdir()
            (file_root / "A.png").write_bytes(self._png_bytes())
            (file_root / "B.png").write_bytes(self._png_bytes())
            file_limited = execute_tool(None, "audit_png_assets", {
                "localDir": str(file_root), "maxFiles": 1,
            })
            self.assertFalse(file_limited["coverage"]["complete"])
            self.assertEqual(file_limited["coverage"]["truncatedReason"], "file_limit")

            oversize_root = parent / "oversize"
            oversize_root.mkdir()
            (oversize_root / "large.png").write_bytes(self._png_bytes())
            with mock.patch.object(png_asset_auditor, "MAX_FILE_BYTES", 10):
                oversize = execute_tool(None, "audit_png_assets", {"localDir": str(oversize_root)})
            self.assertEqual(oversize["coverage"]["oversizeFiles"], 1)
            self.assertEqual(oversize["coverage"]["truncatedReason"], "file_size_limit")

            decoded_root = parent / "decoded-cap"
            decoded_root.mkdir()
            (decoded_root / "large-raster.png").write_bytes(self._png_bytes())
            with mock.patch.object(png_asset_auditor, "MAX_DECOMPRESSED_BYTES", 10):
                decoded_oversize = execute_tool(None, "audit_png_assets", {"localDir": str(decoded_root)})
            self.assertEqual(decoded_oversize["coverage"]["oversizeFiles"], 1)
            self.assertEqual(decoded_oversize["coverage"]["truncatedReason"], "decompressed_byte_limit")

            decoded_budget_root = parent / "decoded-budget"
            decoded_budget_root.mkdir()
            (decoded_budget_root / "raster.png").write_bytes(self._png_bytes())
            with mock.patch.object(png_asset_auditor, "MAX_TOTAL_DECOMPRESSED_BYTES", 1):
                decoded_budget = execute_tool(None, "audit_png_assets", {"localDir": str(decoded_budget_root)})
            self.assertEqual(decoded_budget["files"][0]["status"], "skipped")
            self.assertEqual(decoded_budget["coverage"]["truncatedReason"], "decompressed_byte_budget")

            pixel_root = parent / "pixel-cap"
            pixel_root.mkdir()
            (pixel_root / "small.png").write_bytes(self._png_bytes())
            with mock.patch.object(png_asset_auditor, "MAX_TOTAL_PIXELS", 3):
                pixel_limited = execute_tool(None, "audit_png_assets", {"localDir": str(pixel_root)})
            self.assertEqual(pixel_limited["files"][0]["status"], "skipped")
            self.assertEqual(pixel_limited["coverage"]["truncatedReason"], "total_pixel_limit")

            symlink_root = parent / "symlink"
            symlink_root.mkdir()
            outside = parent / "outside.png"
            outside.write_bytes(self._png_bytes())
            try:
                (symlink_root / "linked.png").symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink test unavailable: {exc}")
            symlink_result = execute_tool(None, "audit_png_assets", {"localDir": str(symlink_root)})
            self.assertEqual(symlink_result["coverage"]["skippedSymlinks"], 1)
            self.assertFalse(symlink_result["coverage"]["complete"])
            self.assertEqual(symlink_result["summary"]["totalFiles"], 0)


class TestDataStoreSafetyAudit(unittest.TestCase):
    def test_protected_calls_comments_strings_and_concurrency_review(self):
        from mcp_core import (BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool,
                              is_tool_call_read_only)

        with tempfile.TemporaryDirectory(prefix="arena-datastore-audit-") as temp_dir:
            root = Path(temp_dir)
            (root / "Main.server.lua").write_text(
                'local store = DataStoreService:GetDataStore("SecretStore")\n'
                '-- store:SetAsync("comment-key", value)\n'
                'local docs = "store:GetAsync(\'string-key\')"\n'
                'local ok, value = pcall(function()\n'
                '    return store:GetAsync("HiddenKey")\n'
                'end)\n'
                'store:SetAsync("HiddenKey", value)\n',
                encoding="utf-8",
            )
            self.assertIn("audit_datastore_safety", TOOL_MAP)
            self.assertTrue(is_tool_call_read_only("audit_datastore_safety", {}))
            result = execute_tool(None, "audit_datastore_safety", {"localDir": str(root)})
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["coverage"]["callsAnalyzed"], 2)
            self.assertEqual(result["coverage"]["protectedCalls"], 1)
            self.assertEqual(result["coverage"]["unprotectedCalls"], 1)
            self.assertEqual(result["summary"]["operationsByMethod"], {"GetAsync": 1, "SetAsync": 1})
            self.assertEqual(result["summary"]["findingsByRule"], {"RBXDS001": 1, "RBXDS002": 1})
            self.assertEqual({finding["ruleId"] for finding in result["findings"]}, {
                "RBXDS001", "RBXDS002",
            })
            serialized = json.dumps(result)
            for private_text in (str(root), "SecretStore", "HiddenKey", "comment-key", "string-key"):
                self.assertNotIn(private_text, serialized)
            inspector = MCPDispatcher(BridgeClient(read_only=True))
            self.assertFalse(inspector._invoke_tool("audit_datastore_safety", {
                "localDir": str(root), "limit": 1,
            })["isError"])

    def test_multiline_xpcall_and_custom_profile_methods_are_not_misclassified(self):
        from mcp_core import execute_tool

        with tempfile.TemporaryDirectory(prefix="arena-datastore-xpcall-") as temp_dir:
            root = Path(temp_dir)
            (root / "ProfileStore.lua").write_text(
                "local ok, result = xpcall(\n"
                "    function()\n"
                "        return data_store:UpdateAsync(key, transform)\n"
                "    end,\n"
                "    debug.traceback\n"
                ")\n"
                "function ProfileStore:GetAsync(key)\n"
                "    return self:GetAsync(key)\n"
                "end\n"
                "local ok2, value = pcall(function()\n"
                "    return self.data_store:GetAsync(key)\n"
                "end)\n"
                "local function attempt(fn)\n"
                "    return pcall(fn)\n"
                "end\n"
                "attempt(function()\n"
                "    return data_store:RemoveAsync(key)\n"
                "end)\n",
                encoding="utf-8",
            )
            result = execute_tool(None, "audit_datastore_safety", {"localDir": str(root)})
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["summary"]["operationsByMethod"], {
                "GetAsync": 1, "RemoveAsync": 1, "UpdateAsync": 1,
            })
            self.assertEqual(result["coverage"]["protectedCalls"], 2)
            self.assertEqual(result["coverage"]["unprotectedCalls"], 1)
            self.assertEqual(result["summary"]["findingsByRule"]["RBXDS001"], 1)

    def test_finding_pagination_and_argument_validation(self):
        from mcp_core import execute_tool, validate_action_arguments

        with tempfile.TemporaryDirectory(prefix="arena-datastore-pages-") as temp_dir:
            root = Path(temp_dir)
            (root / "A.lua").write_text("store:GetAsync(key)\n", encoding="utf-8")
            (root / "B.lua").write_text("data_store:SetAsync(key, value)\n", encoding="utf-8")
            pages = [execute_tool(None, "audit_datastore_safety", {
                "localDir": str(root), "cursor": cursor, "limit": 1,
            }) for cursor in range(3)]
            self.assertEqual([page["summary"]["totalFindings"] for page in pages], [3, 3, 3])
            self.assertEqual([page["summary"]["nextCursor"] for page in pages], [1, 2, None])
            self.assertEqual([page["findings"][0]["ruleId"] for page in pages], [
                "RBXDS001", "RBXDS001", "RBXDS002",
            ])
            self.assertIn("between 1 and 1000", validate_action_arguments(
                "audit_datastore_safety", {"localDir": str(root), "maxFiles": 1001}))
            self.assertIn("between 1 and 30", validate_action_arguments(
                "audit_datastore_safety", {"localDir": str(root), "timeBudgetSeconds": 0}))

    def test_file_source_finding_and_symlink_bounds(self):
        from mcp_core import execute_tool
        import datastore_auditor

        with tempfile.TemporaryDirectory(prefix="arena-datastore-bounds-") as temp_dir:
            parent = Path(temp_dir)
            file_root = parent / "file-cap"
            file_root.mkdir()
            (file_root / "A.lua").write_text("store:GetAsync(key)\n", encoding="utf-8")
            (file_root / "B.lua").write_text("store:GetAsync(key)\n", encoding="utf-8")
            file_limited = execute_tool(None, "audit_datastore_safety", {
                "localDir": str(file_root), "maxFiles": 1,
            })
            self.assertFalse(file_limited["coverage"]["complete"])
            self.assertEqual(file_limited["coverage"]["truncatedReason"], "file_limit")

            source_root = parent / "source-cap"
            source_root.mkdir()
            (source_root / "Large.lua").write_text("store:GetAsync(key)\n", encoding="utf-8")
            with mock.patch.object(datastore_auditor, "MAX_SINGLE_SOURCE_BYTES", 4):
                source_limited = execute_tool(None, "audit_datastore_safety", {"localDir": str(source_root)})
            self.assertEqual(source_limited["coverage"]["oversizeFiles"], 1)
            self.assertEqual(source_limited["coverage"]["truncatedReason"], "file_size_limit")

            finding_root = parent / "finding-cap"
            finding_root.mkdir()
            (finding_root / "Writes.lua").write_text("store:SetAsync(key, value)\n", encoding="utf-8")
            with mock.patch.object(datastore_auditor, "MAX_FINDINGS", 1):
                finding_limited = execute_tool(None, "audit_datastore_safety", {"localDir": str(finding_root)})
            self.assertEqual(finding_limited["summary"]["totalFindings"], 1)
            self.assertEqual(finding_limited["coverage"]["truncatedReason"], "finding_limit")

            symlink_root = parent / "symlink"
            symlink_root.mkdir()
            outside = parent / "outside.lua"
            outside.write_text("store:GetAsync(key)\n", encoding="utf-8")
            try:
                (symlink_root / "linked.lua").symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink test unavailable: {exc}")
            symlink_result = execute_tool(None, "audit_datastore_safety", {"localDir": str(symlink_root)})
            self.assertEqual(symlink_result["coverage"]["skippedSymlinks"], 1)
            self.assertFalse(symlink_result["coverage"]["complete"])
            self.assertEqual(symlink_result["coverage"]["filesScanned"], 0)


class TestViewportQualityControls(unittest.TestCase):
    def test_quality_preserves_output_size_and_reports_internal_resolution(self):
        tree = {"name": "Workspace", "className": "Workspace", "children": [{
            "name": "Center", "className": "Part", "properties": {
                "Size": [4, 4, 4], "Position": [0, 0, 0], "Anchored": True,
            },
        }]}
        for quality, expected in (("draft", (160, 100)), ("balanced", (240, 150)), ("high", (320, 200))):
            with self.subTest(quality=quality):
                png, meta = render_scene_png(tree, width=320, height=200, include_hud=False,
                                             show_grid=False, quality=quality)
                self.assertEqual(decode_png_rgba(png)[:2], (320, 200))
                self.assertEqual((meta["internalWidth"], meta["internalHeight"]), expected)
                self.assertEqual(meta["quality"], quality)
        with self.assertRaisesRegex(ValueError, "quality"):
            render_scene_png(tree, quality="ultra")

    def test_offscreen_parts_are_culled_and_draft_quality_prunes_the_nearest_budget(self):
        tree = {"name": "Workspace", "className": "Workspace", "children": [
            {"name": "Near", "className": "Part", "properties": {
                "Size": [4, 4, 4], "Position": [0, 0, 0], "Anchored": True,
            }},
            {"name": "Far", "className": "Part", "properties": {
                "Size": [4, 4, 4], "Position": [10000, 0, 0], "Anchored": True,
            }},
        ]}
        _, culled = render_scene_png(tree, width=320, height=200, include_hud=False,
                                     show_grid=False, explicit_cam_pos=(0, 12, 28),
                                     explicit_look_at=(0, 0, 0), quality="high")
        self.assertEqual(culled["partsTotal"], 2)
        self.assertGreaterEqual(culled["partsCulledByView"], 1)
        self.assertGreater(culled["facesRasterized"], 0)

        many = {"name": "Workspace", "className": "Workspace", "children": [
            {"name": f"Part_{index:04d}", "className": "Part", "properties": {
                "Size": [1, 1, 1], "Position": [index % 40, (index // 40) % 8, index // 320], "Anchored": True,
            }} for index in range(1203)
        ]}
        _, draft = render_scene_png(many, width=240, height=160, include_hud=False,
                                    show_grid=False, quality="draft")
        self.assertEqual(draft["partsTotal"], 1203)
        self.assertEqual(draft["partsRendered"], 1200)
        self.assertEqual(draft["partsPrunedForQuality"], 3)

    def test_quality_is_wired_through_offline_viewport_and_dashboard_metrics(self):
        rendered = bridge_server._cached_offline_viewport(
            "showcase:starter_village", 418093, "horror_mansion", "perspective",
            False, True, True, 320, 200, 0.0, 0.0, 1.0, "draft", False,
        )
        self.assertTrue(rendered["ok"])
        self.assertEqual(rendered["meta"]["quality"], "draft")
        self.assertEqual((rendered["meta"]["width"], rendered["meta"]["internalWidth"]), (320, 160))
        self.assertTrue(rendered["imageBase64"])

        html = dashboard_source("index.html")
        script = dashboard_source("dashboard.js")
        self.assertIn('id="vp3d-quality"', html)
        self.assertIn("quality,", script)
        self.assertIn("Frustum-culled", script)
        self.assertIn("Budget-pruned", script)
        self.assertIn("sc.partsPrunedForQuality", script)


LIVE_HTTP_CLASSES = (
    "TestConnectionDiagnostics",
    "TestEndToEndBridgeAndMCP",
    "TestV54ConfirmationGate",
    "TestV55DiscoveryTunnelAndSecurity",
    "TestV61SecurityHardening",
    "TestV61SnapshotRestore",
    "TestV61RunTestezSuite",
    "TestV61AssetReferencesLive",
    "TestV61PolicyAndKitResources",
    "TestV5OpsPlatform",
)


if __name__ == "__main__":
    # `python3 -B test_bridge_mcp.py [--fast|--unit] [TestClass[.test_method] ...]`
    #
    # --fast skips only the two nested-suite blocks (see nested_suite_reason); every
    # test method still runs. --unit also drops the HTTP classes listed above. Naming
    # tests used to be ignored and run the whole module, so the inner loop needed a
    # separate loader script - it does not now. No flag = the full suite, which is
    # what CI runs.
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    unknown = flags - {"--fast", "--unit"}
    if unknown:
        raise SystemExit(f"unknown flag(s): {', '.join(sorted(unknown))} (use --fast or --unit)")
    wanted = [a for a in sys.argv[1:] if not a.startswith("--")]
    if flags:
        os.environ["ARENA_FAST_SUITE"] = "1"
    # Computed, not typed: a message that hardcodes "14 classes (45 tests)" is stale the
    # moment a class is added, which is the drift docs/FACTS.md exists to prevent.
    offline = sorted(n for n, o in vars(sys.modules[__name__]).items()
                     if isinstance(o, type) and issubclass(o, unittest.TestCase)
                     and o is not unittest.TestCase and n not in LIVE_HTTP_CLASSES)
    if "--unit" in flags:
        print(f"unit mode: {len(offline)} offline classes - no port is bound and the two "
              "nested self-test suite runs are skipped")
    elif "--fast" in flags:
        print("fast mode: every test runs, skipping the two nested self-test suite runs "
              "(~200 s of the full run)")
    loader = unittest.defaultTestLoader
    if wanted:
        suite = loader.loadTestsFromNames(wanted, module=sys.modules[__name__])
    elif "--unit" in flags:
        suite = loader.loadTestsFromNames(offline, module=sys.modules[__name__])
    else:
        suite = loader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if os.environ.get("ARENA_SELF_TEST_CHILD"):
        print("ARENA_TOOL_METRICS=" + json.dumps(TOOL_TEST_METRICS, sort_keys=True))
    raise SystemExit(0 if result.wasSuccessful() else 1)
