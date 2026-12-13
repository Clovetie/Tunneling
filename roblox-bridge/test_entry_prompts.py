#!/usr/bin/env python3
"""Tests for the six entry briefs in `entry_prompts.py`.

The contract these tests defend:

  * every advertised prompt renders, with or without a bridge;
  * every brief carries the operator-reply contract — an agent that opens one
    brief must know that a human's Live Chat message is answered with
    `operator_chat(action='reply')`, not ignored;
  * every brief carries the effort ladder and the evidence rules, so "done"
    means the same thing in all six;
  * live posture and bus lines appear when a bridge answers and the explicit
    fallbacks appear when it does not, so a brief never implies it measured
    something it did not.

Offline: the stub client answers the two calls prompt rendering makes.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import entry_prompts  # noqa: E402
import mcp_core  # noqa: E402
from mcp_core import (  # noqa: E402
    BUS_FALLBACK,
    ENTRY_PROMPT_NAMES,
    POLICY_FALLBACK,
    PROMPTS,
    BridgeClient,
    MCPDispatcher,
    get_mcp_prompt,
)

ENTRY_NAMES = ["arena_entry", "build_entry", "research_entry", "ops_entry", "fleet_entry", "no_pc_entry"]


def render(name, args=None, client=None):
    return get_mcp_prompt(name, args or {}, client)["messages"][0]["content"]["text"]


class TestPromptSpecs(unittest.TestCase):
    def test_six_entry_prompts_are_advertised_first(self):
        names = [p["name"] for p in PROMPTS]
        self.assertEqual(names[: len(ENTRY_NAMES)], ENTRY_NAMES)
        self.assertEqual(len({p["name"] for p in PROMPTS}), len(PROMPTS), "duplicate prompt name")

    def test_every_entry_name_is_a_registered_prompt_and_vice_versa(self):
        self.assertEqual(set(ENTRY_NAMES), set(ENTRY_PROMPT_NAMES))
        registered = {p["name"] for p in PROMPTS}
        self.assertTrue(set(ENTRY_NAMES) <= registered)

    def test_specs_carry_usable_metadata(self):
        for spec in entry_prompts.ENTRY_PROMPTS:
            with self.subTest(prompt=spec["name"]):
                self.assertTrue(spec["title"])
                self.assertGreater(len(spec["description"]), 60)
                args = {a["name"] for a in spec["arguments"]}
                self.assertEqual(args, {"task", "effort"})
                for arg in spec["arguments"]:
                    self.assertIsInstance(arg["required"], bool)
                    self.assertTrue(arg["description"])

    def test_prompt_list_through_the_dispatcher_starts_with_the_entry_brief(self):
        dispatcher = MCPDispatcher(BridgeClient(read_only=False))
        response = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "prompts/list",
                                              "params": {}})
        listed = response["result"]["prompts"]
        self.assertEqual(len(listed), len(PROMPTS))
        self.assertEqual(listed[0]["name"], "arena_entry")


class TestRendering(unittest.TestCase):
    def test_every_brief_renders_without_a_bridge_and_admits_it(self):
        for name in ENTRY_NAMES:
            with self.subTest(prompt=name):
                text = render(name)
                self.assertGreater(len(text), 3000)
                self.assertIn(POLICY_FALLBACK, text)
                self.assertIn(BUS_FALLBACK, text)

    def test_every_brief_carries_the_operator_reply_contract(self):
        for name in ENTRY_NAMES:
            with self.subTest(prompt=name):
                text = render(name)
                self.assertIn("operatorLiveChat", text)
                self.assertIn('operator_chat {"action":"reply"', text)
                self.assertIn("Never say you replied unless", text)
                # The chat block is complete in each brief, not a pointer to another.
                self.assertIn("pinned directives", text.lower())
                self.assertIn('agent_bus {"action":"register"', text)
                self.assertIn('agent_bus {"action":"public_intent"', text)
                self.assertIn('operator_chat {"action":"poll","agentId"', text)
                self.assertIn('operator_chat {"action":"ack","agentId"', text)
                self.assertIn("not chain-of-thought", text)

    def test_every_brief_carries_effort_evidence_and_safety(self):
        for name in ENTRY_NAMES:
            with self.subTest(prompt=name):
                text = render(name, {"effort": "deep"})
                self.assertIn("EFFORT LADDER", text)
                self.assertIn("EVIDENCE AND HONESTY", text)
                self.assertIn("SAFETY —", text)
                self.assertIn("STATUS   done | blocked | in progress", text)
                self.assertIn("quick", text)
                self.assertIn("unverified", text)

    def test_task_and_effort_are_echoed_and_validated(self):
        text = render("build_entry", {"task": "add a shop UI", "effort": "deep"})
        self.assertIn("add a shop UI", text)
        self.assertIn("Effort setting: deep", text)
        fallback = render("build_entry", {"effort": "banana"})
        self.assertIn("Effort setting: standard", fallback)

    def test_a_missing_task_says_infer_rather_than_inventing_one(self):
        text = render("arena_entry")
        self.assertIn("infer it from the operator chat", text)

    def test_briefs_name_the_tools_they_recommend(self):
        corpus = "\n".join(render(name) for name in ENTRY_NAMES)
        for tool in ("diagnose_connection", "get_studio_state", "survey_place", "script_read",
                     "multi_edit", "luau_check", "run_playtest_scenario", "get_console_output",
                     "agent_bus", "operator_chat", "web_fetch", "web_search", "web_download",
                     "search_skills", "browse_kit", "manage_snapshots", "drift_and_sync",
                     "run_testez_suite", "audit_ui_layout", "capture_viewport", "bridge_ops"):
            with self.subTest(tool=tool):
                self.assertIn(tool, corpus)

    def test_the_universal_brief_names_every_tool_and_resource(self):
        # "Covers everything" is only true if a reader can find every surface
        # from the one brief an agent is most likely to open.
        arena = render("arena_entry")
        for tool in mcp_core.TOOL_SPECS:
            with self.subTest(tool=tool["name"]):
                self.assertIn(tool["name"], arena)
        for resource in mcp_core.RESOURCES:
            with self.subTest(resource=resource["uri"]):
                self.assertIn(resource["uri"], arena)

    def test_specialised_briefs_point_at_their_own_surface(self):
        self.assertIn("gh_relay.py", render("no_pc_entry"))
        self.assertIn("sandbox_up.py", render("no_pc_entry"))
        self.assertIn("web_download", render("research_entry"))
        self.assertIn("audit_verify", render("ops_entry"))
        self.assertIn("task_claim", render("fleet_entry"))
        self.assertIn("install_kit_module", render("build_entry"))

    def test_devforum_and_toolbox_guidance_separates_research_from_asset_rights(self):
        research = render("research_entry")
        build = render("build_entry")
        for phrase in ("DevForum", "Toolbox", "numeric asset ID proves neither",
                       "insert_asset", "stripScripts:true", "ServerStorage"):
            with self.subTest(prompt="research_entry", phrase=phrase):
                self.assertIn(phrase, research)
        for phrase in ("rights basis", "licence or", "licensed local registry",
                       "ServerStorage", "audit_asset_references"):
            with self.subTest(prompt="build_entry", phrase=phrase):
                self.assertIn(phrase, build)

        insert_asset = next(spec for spec in mcp_core.TOOL_SPECS if spec["name"] == "insert_asset")
        self.assertIn("does not verify", insert_asset["description"])
        self.assertIn("rights check", insert_asset["description"])
        strip = insert_asset["inputSchema"]["properties"]["stripScripts"]["description"]
        self.assertIn("only", strip)
        self.assertIn("does not verify rights", strip)

    def test_unknown_prompt_is_refused_everywhere(self):
        with self.assertRaises(KeyError):
            get_mcp_prompt("arena_entry_v2", {}, None)
        with self.assertRaises(KeyError):
            entry_prompts.render("nope")


class _StubClient:
    """Answers exactly the two calls prompt rendering makes."""

    def __init__(self, fail=False):
        self.fail = fail

    def ops_action(self, payload):
        if self.fail:
            raise OSError("bridge down")
        return {
            "riskLevel": "ok", "exposed": False, "actionableRisks": 0, "risks": [],
            "auth": {"mode": "scoped", "readOnly": False,
                     "tokens": {"count": 2, "active": 2, "revoked": 0, "expired": 0,
                                "byRole": {"admin": 1, "read": 1}}},
            "confirmGate": {"mode": "write", "gatedToolCount": 7, "gatedJobKinds": ["run_luau"],
                            "destructiveNotGated": []},
            "network": {"bind": {"host": "127.0.0.1", "port": 8123, "public": False},
                        "maxBodyBytes": 33554432,
                        "cors": {"allowlist": [], "policy": "same-origin only"}},
            "tunnel": {"state": "stopped", "publicUrl": ""},
        }

    def bus_action(self, payload):
        if self.fail:
            raise OSError("bridge down")
        action = payload.get("action")
        if action == "stats":
            return {"agents": 2, "agentsOnline": 1, "tasks": 1, "cursor": 42}
        if action == "agents":
            return {"agents": [{"name": "Gemini 4 Argon", "role": "partner", "online": True,
                                "openTasks": 1, "ageSeconds": 3}]}
        if action == "tasks":
            return {"tasks": [{"id": "task-abcd", "status": "in_progress", "priority": "high",
                               "title": "Polish shop UI", "assignee": "Gemini 4 Argon",
                               "dependsOn": []}]}
        return {}


class TestLiveState(unittest.TestCase):
    def test_live_posture_and_bus_are_rendered_when_the_bridge_answers(self):
        text = render("ops_entry", {}, _StubClient())
        self.assertNotIn(POLICY_FALLBACK, text)
        self.assertNotIn(BUS_FALLBACK, text)
        self.assertIn("riskLevel: ok", text)
        self.assertIn("bind: 127.0.0.1:8123", text)
        self.assertIn("confirm gate: write", text)
        self.assertIn("Bus stats: 2 agents", text)
        self.assertIn("Gemini 4 Argon", text)
        self.assertIn("task-abcd", text)

    def test_a_dead_bridge_falls_back_and_says_so(self):
        text = render("arena_entry", {}, _StubClient(fail=True))
        self.assertIn(POLICY_FALLBACK, text)
        self.assertIn(BUS_FALLBACK, text)

    def test_completion_offers_the_effort_values(self):
        result = mcp_core.complete_mcp_argument(None, {
            "ref": {"type": "ref/prompt", "name": "arena_entry"},
            "argument": {"name": "effort", "value": "d"},
        })
        values = result["completion"]["values"]
        self.assertEqual(values[0], "deep")
        self.assertTrue(set(values) <= {"quick", "standard", "deep"})

    def test_completion_for_an_unhandled_entry_argument_is_empty_not_an_error(self):
        result = mcp_core.complete_mcp_argument(None, {
            "ref": {"type": "ref/prompt", "name": "arena_entry"},
            "argument": {"name": "task", "value": "shop"},
        })
        self.assertEqual(result["completion"]["values"], [])


class TestRegistrationWiring(unittest.TestCase):
    def test_the_briefs_travel_through_prompts_get_with_a_description(self):
        for name in ENTRY_NAMES:
            with self.subTest(prompt=name):
                payload = get_mcp_prompt(name, {"task": "x"}, None)
                self.assertEqual(payload["messages"][0]["role"], "user")
                self.assertTrue(payload["description"])

    def test_prompt_count_is_reported_by_the_bridge_surface(self):
        self.assertEqual(len(PROMPTS), 16)
        self.assertEqual(sum(1 for p in PROMPTS if p["name"] in ENTRY_PROMPT_NAMES), 6)

    def test_entry_prompt_names_do_not_collide_with_tools(self):
        tool_names = {t["name"] for t in mcp_core.TOOL_SPECS}
        self.assertEqual(tool_names & set(ENTRY_NAMES), set())

    def test_the_entry_briefs_are_valid_utf8_text_without_template_braces(self):
        # A stray `{task}` or `{posture}` would mean a formatting bug that renders
        # literally to the agent.
        for name in ENTRY_NAMES:
            text = render(name, {"task": "t"})
            self.assertNotIn("{task}", text)
            self.assertNotIn("{effort}", text)
            self.assertNotIn("{policy_lines}", text)
            self.assertNotIn("{bus_lines}", text)
            json.dumps(text)  # serialisable, as MCP will do


if __name__ == "__main__":
    unittest.main(verbosity=2)
