"""Research-tranche upgrades: --defer-tools, property suggestions, tunnel doctor.

- `--defer-tools` (Chrrxs/robloxstudio-mcp pattern): `tools/list` starts with
  the core set; `search_tools` reveals specialized tools for the process and
  emits `notifications/tools/list_changed`. Hidden tools stay callable.
- Property-name suggestions (EL4CTEO/rbx-studio-mcp pattern): a failed
  `set_properties` key like `Anchorred` comes back with `Anchored` attached.
- Tunnel doctor: `GET /api/tunnel` gains a secret-free exposure checklist
  (credential, binary, named token, public health, CORS, gate posture).

Dispatcher-level tests use a stub client, so no Studio peer or port is needed.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import mcp_core  # noqa: E402  (sys.path setup above, same pattern as sibling test files)


class StubClient:
    def __init__(self, read_only=False):
        self.read_only = read_only

    def bus_action(self, payload):
        return {}


def visible_names(dispatcher):
    return [t["name"] for t in dispatcher.visible_tools()]


class TestDeferTools(unittest.TestCase):
    def test_off_by_default_advertises_everything(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient())
        self.assertFalse(dispatcher.defer_tools)
        self.assertEqual(len(dispatcher.visible_tools()), len(mcp_core.TOOL_SPECS))
        self.assertFalse(dispatcher.capabilities(modern=False)["tools"]["listChanged"])

    def test_on_advertises_core_only_until_revealed(self):
        notes = []
        dispatcher = mcp_core.MCPDispatcher(StubClient(), defer_tools=True,
                                            notifier=notes.append)
        names = visible_names(dispatcher)
        self.assertLess(len(names), 40)
        self.assertIn("search_tools", names)
        self.assertIn("multi_edit", names)
        self.assertNotIn("generate_mesh", names)
        self.assertTrue(dispatcher.capabilities(modern=False)["tools"]["listChanged"])

        result = dispatcher._invoke_tool("search_tools", {"query": "mesh"})
        self.assertFalse(result["isError"])
        reveal = result["structuredContent"]["deferredReveal"]
        self.assertIn("generate_mesh", reveal["revealed"])
        self.assertIn("generate_mesh", visible_names(dispatcher))
        self.assertEqual(reveal["visibleToolCount"], len(visible_names(dispatcher)))
        changed = [n for n in notes if n.get("method") == "notifications/tools/list_changed"]
        self.assertEqual(len(changed), 1)

    def test_hidden_tool_stays_callable_by_name(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient(), defer_tools=True)
        self.assertNotIn("generate_mesh", visible_names(dispatcher))
        with mock.patch.object(mcp_core, "execute_tool", return_value={"ok": True}):
            result = dispatcher._invoke_tool("generate_mesh", {})
        self.assertFalse(result["isError"])

    def test_reveal_via_tools_list_after_search(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient(), defer_tools=True)
        listed = dispatcher.handle_payload(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        first = [t["name"] for t in listed["result"]["tools"]]
        self.assertNotIn("generate_mesh", first)
        dispatcher._invoke_tool("search_tools", {"query": "mesh"})
        listed = dispatcher.handle_payload(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        second = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn("generate_mesh", second)
        self.assertGreater(len(second), len(first))

    def test_read_only_intersects_with_deferral(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient(read_only=True), defer_tools=True)
        self.assertTrue(visible_names(dispatcher))
        for spec in dispatcher.visible_tools():
            self.assertTrue(spec["annotations"].get("readOnlyHint")
                            or spec["name"] in mcp_core.INSPECTOR_MIXED_TOOLS)
        # A write-only tool is not revealed to an Inspector client by search.
        dispatcher._invoke_tool("search_tools", {"query": "prefab"})
        self.assertNotIn("spawn_prefab", visible_names(dispatcher))

    def test_env_fallback_and_explicit_override(self):
        with mock.patch.dict(os.environ, {"BRIDGE_DEFER_TOOLS": "1"}):
            self.assertTrue(mcp_core.MCPDispatcher(StubClient()).defer_tools)
            self.assertFalse(mcp_core.MCPDispatcher(StubClient(), defer_tools=False).defer_tools)
        with mock.patch.dict(os.environ, {"BRIDGE_DEFER_TOOLS": "0"}):
            self.assertFalse(mcp_core.MCPDispatcher(StubClient()).defer_tools)

    def test_instructions_mention_deferral_only_when_on(self):
        on = mcp_core.MCPDispatcher(StubClient(), defer_tools=True)
        self.assertIn("--defer-tools", on._instructions())
        off = mcp_core.MCPDispatcher(StubClient())
        self.assertNotIn("Deferred tool loading is active", off._instructions())


class TestDeferBridgeState(unittest.TestCase):
    def _state(self, **kw):
        import server as bridge_server
        tmp = tempfile.mkdtemp(prefix="arena-defer-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return bridge_server.BridgeState(token="defer-test-token", state_dir=tmp, **kw)

    def test_flag_reaches_dispatcher(self):
        state = self._state(defer_tools=True)
        self.assertTrue(state.defer_tools)
        self.assertTrue(state.mcp_dispatcher.defer_tools)
        self.assertLess(len(state.mcp_dispatcher.visible_tools()), 40)

    def test_env_fallback(self):
        with mock.patch.dict(os.environ, {"BRIDGE_DEFER_TOOLS": "true"}):
            state = self._state()
        self.assertTrue(state.defer_tools)
        self.assertTrue(state.mcp_dispatcher.defer_tools)


class TestPropertySuggestions(unittest.TestCase):
    def test_misspellings_get_corrections(self):
        result = mcp_core._with_property_suggestions({
            "ok": False,
            "failed": {"Anchorred": "bad member", "Postion": "bad member",
                       "Transparancy": "bad member", "Zebra": "bad member"},
            "warnings": ["One or more properties were not applied."],
        })
        suggestions = result["propertySuggestions"]
        self.assertEqual(suggestions["Anchorred"][0], "Anchored")
        self.assertEqual(suggestions["Postion"][0], "Position")
        self.assertEqual(suggestions["Transparancy"][0], "Transparency")
        self.assertNotIn("Zebra", suggestions)
        self.assertTrue(any("Did you mean" in w for w in result["warnings"]))

    def test_case_only_miss_gets_cased_correction(self):
        result = mcp_core._with_property_suggestions({"failed": {"anchored": "bad"}})
        self.assertEqual(result["propertySuggestions"]["anchored"], ["Anchored"])

    def test_nested_mass_shape_is_walked(self):
        result = mcp_core._with_property_suggestions({
            "ok": False,
            "updated": [{"path": "Workspace.Part",
                         "failed": {"CanColide": "bad member"}}],
            "warnings": [],
        })
        self.assertEqual(result["propertySuggestions"]["CanColide"][0], "CanCollide")

    def test_clone_property_failures_are_walked(self):
        result = mcp_core._with_property_suggestions({
            "created": ["Workspace.Part_1"], "count": 1,
            "propertyFailures": {"Anchorred": "bad member"},
        })
        self.assertEqual(result["propertySuggestions"]["Anchorred"][0], "Anchored")

    def test_clean_result_is_untouched(self):
        clean = {"ok": True, "applied": ["Anchored"], "warnings": []}
        self.assertEqual(mcp_core._with_property_suggestions(clean), clean)

    def test_execute_tool_enriches_set_properties(self):
        class JobClient(StubClient):
            def submit_job(self, kind, payload, **kw):
                return {"status": "done", "ok": True, "logs": [],
                        "result": {"ok": False, "path": "Workspace.Part",
                                   "applied": [], "failed": {"Anchorred": "bad"},
                                   "warnings": ["One or more properties were not applied."]}}

        result = mcp_core.execute_tool(
            JobClient(), "set_properties",
            {"path": "Workspace.Part", "properties": {"Anchorred": True}})
        self.assertEqual(result["propertySuggestions"]["Anchorred"][0], "Anchored")


class TestTunnelDoctor(unittest.TestCase):
    def _state(self, token="doctor-test-token"):
        import server as bridge_server
        tmp = tempfile.mkdtemp(prefix="arena-doctor-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return bridge_server.BridgeState(token=token, state_dir=tmp)

    def test_report_carries_doctor_checks_without_secrets(self):
        state = self._state()
        report = state.tunnel_report()
        doctor = report["doctor"]
        ids = {c["id"] for c in doctor["checks"]}
        self.assertTrue({"credential", "binary", "publicHealth", "cors", "posture"} <= ids)
        credential = next(c for c in doctor["checks"] if c["id"] == "credential")
        self.assertEqual(credential["status"], "pass")
        self.assertNotIn("doctor-test-token", json.dumps(doctor))

    def test_open_bridge_fails_the_credential_check(self):
        state = self._state(token="")
        doctor = state.tunnel_report()["doctor"]
        credential = next(c for c in doctor["checks"] if c["id"] == "credential")
        self.assertEqual(credential["status"], "fail")
        self.assertGreaterEqual(doctor["failing"], 1)
        self.assertIn("token", doctor["worstDetail"])

    def test_verified_public_url_is_public_ready(self):
        state = self._state()
        state.tunnel.public_url = "https://example.trycloudflare.com"
        state.tunnel.state = "online"
        state.tunnel.health.update({"ok": True, "detail": "HTTP 200 (v7.5.0)"})
        doctor = state.tunnel_report()["doctor"]
        self.assertTrue(doctor["publicReady"])
        health = next(c for c in doctor["checks"] if c["id"] == "publicHealth")
        self.assertEqual(health["status"], "pass")

    def test_ops_report_uses_the_same_tunnel_report(self):
        state = self._state()
        ops = state.ops_report()
        self.assertIn("doctor", ops["tunnel"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
