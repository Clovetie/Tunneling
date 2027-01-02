"""Research-tranche upgrades: --defer-tools, property suggestions, tunnel doctor.

- `--defer-tools` (Chrrxs/robloxstudio-mcp pattern): `tools/list` starts with
  the core set; `search_tools` reveals specialized tools for the process and
  emits `notifications/tools/list_changed`. Hidden tools stay callable.
- Property-name suggestions (EL4CTEO/rbx-studio-mcp pattern): a failed
  `set_properties` key like `Anchorred` comes back with `Anchored` attached.
- Tunnel doctor: `GET /api/tunnel` gains a secret-free exposure checklist
  (credential, binary, named token, public health, CORS, gate posture), a
  transport-limits check (a Cloudflare Quick Tunnel has no SSE and a 200
  in-flight cap) and the child's own metrics channel (`/ready`, `/quicktunnel`).

Dispatcher-level tests use a stub client, so no Studio peer or port is needed.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import pathlib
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
        state.tunnel.health.update({"ok": True, "detail": "HTTP 200 (v8.5.0)"})
        doctor = state.tunnel_report()["doctor"]
        self.assertTrue(doctor["publicReady"])
        health = next(c for c in doctor["checks"] if c["id"] == "publicHealth")
        self.assertEqual(health["status"], "pass")

    def test_ops_report_uses_the_same_tunnel_report(self):
        state = self._state()
        ops = state.ops_report()
        self.assertIn("doctor", ops["tunnel"])

    def test_quick_tunnel_url_stability_warns_about_rotation(self):
        state = self._state()
        state.tunnel.state = "online"
        state.tunnel.health.update({"ok": True, "detail": "HTTP 200 (v8.5.0)"})
        state.tunnel.public_url = "https://example-quick.trycloudflare.com"
        checks = {c["id"]: c for c in state.tunnel_report()["doctor"]["checks"]}
        self.assertIn("urlStability", checks)
        self.assertEqual(checks["urlStability"]["status"], "warn")
        self.assertIn("rotates", checks["urlStability"]["detail"])


class _FakeChild:
    """Stands in for a live cloudflared process: only `poll` is inspected."""

    pid = 4242

    def poll(self):
        return None


class TestTunnelMetricsChannel(unittest.TestCase):
    """cloudflared's own routes replace guessing edge state from log lines.

    `/ready` answers `{"readyConnections": N}` (503 with 0 while unconnected) and
    `/quicktunnel` answers `{"hostname": "..."}`. Both are read from the loopback
    metrics server the supervisor pins with `--metrics`.
    """

    NAMED_TOKEN = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="

    def _manager(self, **kwargs):
        import tunnel_manager
        tmp = tempfile.mkdtemp(prefix="arena-tunnel-metrics-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        flavor = kwargs.pop("flavor", "cloudflared")
        kwargs.setdefault("binary", sys.executable)
        kwargs.setdefault("state_dir", tmp)
        tunnel = tunnel_manager.TunnelManager(port=8077, flavor=flavor, **kwargs)
        # `_detect()` resolves a PATH binary and these unit tests never spawn one,
        # so set the resolved pair directly.
        tunnel.flavor = flavor
        tunnel.binary = sys.executable
        return tunnel_manager, tunnel

    def _attach(self, tunnel):
        child = _FakeChild()
        tunnel.metrics_port = 20241
        tunnel._proc = child
        tunnel._last_metrics_poll = 0.0
        return child

    def test_cloudflared_command_pins_metrics_and_short_grace_period(self):
        _module, tunnel = self._manager()
        tunnel.grace_period = "12s"
        cmd = tunnel._command()
        self.assertIn("--metrics", cmd)
        endpoint = cmd[cmd.index("--metrics") + 1]
        self.assertTrue(endpoint.startswith("127.0.0.1:"), endpoint)
        self.assertEqual(cmd[cmd.index("--grace-period") + 1], "12s")
        # Quick tunnels still get their --url; the new flags are additive.
        self.assertIn("--url", cmd)
        # ... and a named connector keeps `run --token`, never `--url`.
        _module, named = self._manager(named_token=self.NAMED_TOKEN)
        named_cmd = named._command()
        self.assertIn("run", named_cmd)
        self.assertIn("--token", named_cmd)
        self.assertNotIn("--url", named_cmd)
        self.assertIn("--metrics", named_cmd)

    def test_metrics_and_edge_flags_are_opt_out_and_validated(self):
        module, tunnel = self._manager()
        tunnel.metrics_enabled = False
        self.assertNotIn("--metrics", tunnel._command())
        with mock.patch.dict(os.environ, {module.GRACE_PERIOD_ENV: "soon"}, clear=False):
            self.assertEqual(module._env_grace_period(), module.DEFAULT_GRACE_PERIOD)
        with mock.patch.dict(os.environ, {module.GRACE_PERIOD_ENV: "45s"}, clear=False):
            self.assertEqual(module._env_grace_period(), "45s")
        with mock.patch.dict(os.environ, {module.EDGE_IP_VERSION_ENV: "6"}, clear=False):
            self.assertEqual(module._env_edge_ip_version(), "6")
            tunnel.edge_ip_version = "6"
            cmd = tunnel._command()
            self.assertEqual(cmd[cmd.index("--edge-ip-version") + 1], "6")
        with mock.patch.dict(os.environ, {module.EDGE_IP_VERSION_ENV: "7"}, clear=False):
            self.assertIsNone(module._env_edge_ip_version())
        tunnel.edge_ip_version = None
        self.assertNotIn("--edge-ip-version", tunnel._command())

    def test_ready_route_reports_edge_connections_without_log_lines(self):
        module, tunnel = self._manager()
        child = self._attach(tunnel)
        tunnel.state = "starting"

        def fake_json(url, timeout=None):
            if url.endswith("/ready"):
                return {"status": 200, "readyConnections": 3, "connectorId": "conn-1"}
            return {"hostname": ""}

        with mock.patch.object(module, "_local_json", side_effect=fake_json):
            tunnel._poll_child_metrics(child)
        status = tunnel.status()
        self.assertEqual(status["metrics"]["readyConnections"], 3)
        self.assertTrue(status["metrics"]["ready"])
        self.assertEqual(status["metrics"]["connectorId"], "conn-1")
        self.assertEqual(status["edgeConnections"], 3)
        self.assertEqual(status["edgeConnectionsSource"], "metrics")
        self.assertEqual(status["metrics"]["endpoint"], "http://127.0.0.1:20241")

    def test_unconnected_ready_route_is_not_read_as_success(self):
        module, tunnel = self._manager()
        child = self._attach(tunnel)
        tunnel.state = "starting"

        def fake_json(url, timeout=None):
            if url.endswith("/ready"):
                return {"status": 503, "readyConnections": 0}
            return {"hostname": ""}

        with mock.patch.object(module, "_local_json", side_effect=fake_json):
            tunnel._poll_child_metrics(child)
        status = tunnel.status()
        self.assertFalse(status["metrics"]["ready"])
        self.assertEqual(status["metrics"]["readyConnections"], 0)
        self.assertEqual(status["edgeConnections"], 0)
        self.assertNotEqual(status["state"], "online")

    def test_dead_metrics_route_is_a_note_not_a_tunnel_failure(self):
        module, tunnel = self._manager()
        child = self._attach(tunnel)
        with mock.patch.object(module, "_local_json", return_value=None):
            for _ in range(3):
                tunnel._last_metrics_poll = 0.0
                tunnel._poll_child_metrics(child)
        self.assertEqual(tunnel.metrics["polls"], 0)
        self.assertEqual(tunnel.metrics["failures"], 3)
        warnings = tunnel.status()["warnings"]
        self.assertTrue(any("metrics server is not answering" in w for w in warnings))
        # Fallback behaviour: the supervisor itself is not in an error state.
        self.assertNotEqual(tunnel.status()["state"], "error")

    def test_quicktunnel_hostname_is_only_a_health_gated_candidate(self):
        module, tunnel = self._manager()
        child = self._attach(tunnel)
        tunnel.state = "starting"

        def fake_json(url, timeout=None):
            if url.endswith("/quicktunnel"):
                return {"hostname": "metrics-gated-test.trycloudflare.com"}
            return {"status": 503, "readyConnections": 0}

        seen = []
        with mock.patch.object(module, "_local_json", side_effect=fake_json), \
                mock.patch.object(tunnel, "_set_url",
                                  side_effect=lambda url, source_proc=None: seen.append((url, source_proc))):
            tunnel._poll_child_metrics(child)
        self.assertEqual(seen, [("https://metrics-gated-test.trycloudflare.com", child)])
        # The structured path feeds the same candidate gate, so nothing is published or logged.
        status = tunnel.status()
        self.assertIsNone(status["publicUrl"])
        self.assertNotIn("metrics-gated-test", json.dumps(status))

    def test_ready_route_body_is_parsed_even_when_it_answers_503(self):
        """`/ready` uses 503 to say "not connected yet", and that body still counts."""
        import http.server
        import threading
        import tunnel_manager

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's interface
                if self.path == "/ready":
                    body = json.dumps({"status": 503, "readyConnections": 0}).encode("utf-8")
                    self.send_response(503)
                else:
                    body = json.dumps({"hostname": "parse-check.trycloudflare.com"}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        ready = tunnel_manager._local_json(f"http://127.0.0.1:{port}/ready")
        self.assertEqual(ready["readyConnections"], 0)
        quick = tunnel_manager._local_json(f"http://127.0.0.1:{port}/quicktunnel")
        self.assertEqual(quick["hostname"], "parse-check.trycloudflare.com")
        # A closed port is "no channel", never an exception in the supervisor loop.
        self.assertIsNone(tunnel_manager._local_json("http://127.0.0.1:1/ready", timeout=0.5))

    def test_named_connector_goes_online_from_ready_route(self):
        module, tunnel = self._manager(named_token=self.NAMED_TOKEN)
        child = self._attach(tunnel)
        tunnel.state = "starting"
        with mock.patch.object(module, "_local_json",
                              return_value={"status": 200, "readyConnections": 4}):
            tunnel._poll_child_metrics(child)
        status = tunnel.status()
        self.assertEqual(status["state"], "online")
        self.assertEqual(status["edgeConnections"], 4)
        self.assertIsNone(status["publicUrl"])


class TestTunnelMetricsIntegration(unittest.TestCase):
    """End to end through the supervisor: a real metrics server on loopback.

    The fake `cloudflared` prints nothing at all, so the only way this bridge can
    learn a hostname is the structured `/quicktunnel` route. Promotion still has
    to pass the public `/api/health` version check, which the dispatcher mocks.
    """

    def test_supervisor_promotes_a_metrics_discovered_hostname(self):
        import socket
        import time
        import tunnel_manager
        from _version import VERSION

        host = "metrics-integration.trycloudflare.com"
        tmp = tempfile.mkdtemp(prefix="arena-metrics-e2e-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        metrics_port = probe.getsockname()[1]
        probe.close()

        fake = pathlib.Path(tmp) / "fake-cloudflared-metrics"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "args = sys.argv\n"
            "port = int(args[args.index('--metrics') + 1].rsplit(':', 1)[1])\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/ready':\n"
            "            body = {'status': 200, 'readyConnections': 2, 'connectorId': 'itest'}\n"
            "        else:\n"
            "            body = {'hostname': '" + host + "'}\n"
            "        raw = json.dumps(body).encode('utf-8')\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(raw)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(raw)\n"
            "    def log_message(self, *args):\n"
            "        return\n"
            "print('INF metrics-only fake connector', flush=True)\n"
            "HTTPServer(('127.0.0.1', port), Handler).serve_forever()\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)

        class HealthResponse:
            status = 200

            def read(self):
                return json.dumps({"ok": True, "version": VERSION}).encode("utf-8")

            def geturl(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        tunnel = tunnel_manager.TunnelManager(
            port=8077, binary=str(fake), flavor="cloudflared", state_dir=tmp,
            health_interval=3600,
        )
        tunnel.metrics_port = metrics_port
        real_urlopen = tunnel_manager.urllib.request.urlopen

        def dispatcher(request, *args, **kwargs):
            url = getattr(request, "full_url", str(request))
            if host in url:
                return HealthResponse()
            return real_urlopen(request, *args, **kwargs)

        try:
            with mock.patch.object(tunnel_manager.urllib.request, "urlopen",
                                   side_effect=dispatcher):
                tunnel.start()
                deadline = time.time() + 20
                while time.time() < deadline and tunnel.status()["state"] != "online":
                    time.sleep(0.1)
                status = tunnel.status()
        finally:
            tunnel.stop()
        self.assertEqual(status["state"], "online",
                         f"metrics-only discovery failed: {status.get('lastError')}")
        self.assertEqual(status["publicUrl"], "https://" + host)
        self.assertEqual(status["edgeConnectionsSource"], "metrics")
        self.assertEqual(status["metrics"]["readyConnections"], 2)
        self.assertEqual(status["metrics"]["connectorId"], "itest")


class TestPortConflictGuard(unittest.TestCase):
    """Two bridges on one port: detect it instead of racing for every request."""

    def _serve(self, payload):
        import http.server
        import threading

        body = json.dumps(payload).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's interface
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_running_bridge_on_the_port_is_named_before_binding(self):
        import server as bridge_server
        port = self._serve({"ok": True, "version": "8.6.5", "mcp_tools": 137})
        found = bridge_server.probe_existing_bridge("127.0.0.1", port)
        self.assertIsNotNone(found)
        self.assertEqual(found["version"], "8.6.5")
        # setup.py runs before the bridge exists, so it needs the same answer.
        import setup as bridge_setup
        self.assertEqual(bridge_setup.existing_bridge_on_port(port)["version"], "8.6.5")
        # 0 means "pick a free port", so it can never be a conflict.
        self.assertIsNone(bridge_server.probe_existing_bridge("127.0.0.1", 0))

    def test_other_services_on_the_port_are_not_mistaken_for_a_bridge(self):
        import server as bridge_server
        port = self._serve({"ok": True, "version": "8.6.5"})       # no mcp_tools
        self.assertIsNone(bridge_server.probe_existing_bridge("127.0.0.1", port))
        port = self._serve({"status": "fine"})                      # not a bridge at all
        self.assertIsNone(bridge_server.probe_existing_bridge("127.0.0.1", port))
        self.assertIsNone(bridge_server.probe_existing_bridge("127.0.0.1", 1, timeout=0.3))

    def test_a_live_bridge_is_never_waited_on(self):
        # The bind retry exists for a port whose previous listener is still leaving
        # TIME_WAIT. A bridge that answers /api/health is a different story: fail at
        # once, because waiting would just race an operator for the same port.
        import threading
        import time as _time
        import server as bridge_server
        first, state = bridge_server.create_http_server(
            port=0, token="guard-token", state_dir=tempfile.mkdtemp(prefix="arena-bind-"))
        self.addCleanup(state._reaper_stop.set)
        self.addCleanup(first.server_close)
        threading.Thread(target=first.serve_forever, daemon=True).start()
        self.addCleanup(first.shutdown)
        port = first.server_address[1]
        started = _time.monotonic()
        with self.assertRaises(OSError):
            bridge_server.create_http_server(port=port, token="guard-token",
                                             state_dir=tempfile.mkdtemp(prefix="arena-bind-"))
        self.assertLess(_time.monotonic() - started, 2.5,
                        "a live bridge must be reported immediately, not retried into")

    def test_windows_listener_is_exclusive_and_unix_keeps_reuse(self):
        import os as _os
        import server as bridge_server
        self.assertEqual(bridge_server.BoundedThreadingHTTPServer.allow_reuse_address,
                         _os.name != "nt")


class TestTunnelFlavorDetection(unittest.TestCase):
    """A requested provider is that binary or nothing, never the other one's."""

    def _manager(self, **kwargs):
        import tunnel_manager
        tmp = tempfile.mkdtemp(prefix="arena-tunnel-flavor-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        kwargs.setdefault("binary", None)
        kwargs.setdefault("state_dir", tmp)
        return tunnel_manager, tunnel_manager.TunnelManager(port=8077, **kwargs)

    @staticmethod
    def _only(mapping):
        return lambda name: mapping.get(name)

    def test_requested_ngrok_without_ngrok_does_not_run_cloudflared(self):
        module, tunnel = self._manager(flavor="ngrok")
        with mock.patch.object(module.shutil, "which",
                               side_effect=self._only({"cloudflared": "C:/cf/cloudflared.exe"})):
            status = tunnel.start()
        self.assertEqual(status["state"], "unavailable")
        self.assertIsNone(tunnel.binary, "never pair flavor ngrok with cloudflared.exe")
        self.assertIn("ngrok", status["lastError"])
        self.assertIn("cloudflared", status["lastError"], "name the provider that IS installed")
        self.assertIn("NEW terminal", status["lastError"])
        self.assertEqual(status["limits"]["provider"], "ngrok")
        self.assertTrue(any("ngrok" in hint for hint in status["installHints"]))

    def test_requested_cloudflared_without_cloudflared_does_not_run_ngrok(self):
        module, tunnel = self._manager(flavor="cloudflared")
        with mock.patch.object(module.shutil, "which",
                               side_effect=self._only({"ngrok": "C:/tools/ngrok.exe"})):
            status = tunnel.start()
        self.assertEqual(status["state"], "unavailable")
        self.assertIsNone(tunnel.binary)
        self.assertIn("cloudflared", status["lastError"])
        self.assertIn("ngrok", status["lastError"])

    def test_requested_provider_that_exists_is_the_one_that_runs(self):
        module, tunnel = self._manager(flavor="ngrok")
        with mock.patch.object(module.shutil, "which",
                               side_effect=self._only({"ngrok": "C:/tools/ngrok.exe",
                                                       "cloudflared": "C:/cf/cloudflared.exe"})):
            self.assertTrue(tunnel._detect())
        self.assertEqual(tunnel.flavor, "ngrok")
        self.assertEqual(tunnel.binary, "C:/tools/ngrok.exe")
        self.assertEqual(tunnel._command()[:2], ["C:/tools/ngrok.exe", "http"])

    def test_auto_still_picks_whatever_is_installed(self):
        module, tunnel = self._manager(flavor="auto")
        with mock.patch.object(module.shutil, "which",
                               side_effect=self._only({"cloudflared": "C:/cf/cloudflared.exe"})):
            self.assertTrue(tunnel._detect())
        self.assertEqual((tunnel.flavor, tunnel.binary), ("cloudflared", "C:/cf/cloudflared.exe"))

    def test_an_explicit_binary_named_after_a_provider_sets_the_flavor(self):
        # `--tunnel-flavor ngrok --tunnel-binary ...\cloudflared.exe` must not run
        # cloudflared with ngrok's arguments; the path is what executes.
        module, tunnel = self._manager(flavor="ngrok", binary="C:/cf/cloudflared.exe")
        # `shutil.which` answers for an explicit path when the file exists.
        with mock.patch.object(module.shutil, "which",
                               side_effect=lambda name: name if "cloudflared" in name else None):
            self.assertTrue(tunnel._detect())
        self.assertEqual(tunnel.flavor, "cloudflared")
        self.assertEqual(tunnel.binary, "C:/cf/cloudflared.exe")

    def test_a_renamed_wrapper_keeps_the_requested_flavor(self):
        # Pinned builds, shims and the test suite's fake connector are all
        # "cloudflared" behind a name that says nothing; the flag is the contract.
        module, tunnel = self._manager(flavor="cloudflared", binary="C:/tmp/fake-gated-tunnel")
        with mock.patch.object(module.shutil, "which",
                               side_effect=lambda name: name if "fake-gated" in name else None):
            self.assertTrue(tunnel._detect())
        self.assertEqual(tunnel.flavor, "cloudflared")
        self.assertIn("tunnel", tunnel._command())


class TestNamedTunnelScript(unittest.TestCase):
    """`tools/start_named_tunnel.ps1` is the documented named-tunnel path on Windows."""

    def _script(self):
        return (pathlib.Path(HERE) / "tools" / "start_named_tunnel.ps1").read_text(encoding="utf-8")

    def test_it_drives_the_supervised_tunnel_and_never_holds_a_token(self):
        text = self._script()
        self.assertIn("--tunnel-name", text)
        self.assertIn("TUNNEL_TOKEN", text)
        self.assertNotIn("--tunnel-token", text, "a token in argv is visible in the process list")
        self.assertIn("PASTE_YOUR_CLOUDFLARE_TUNNEL_TOKEN_HERE", text)
        # A real connector token is base64 JSON well past 60 characters. The script
        # may only carry the placeholder, so a pasted credential cannot ship.
        self.assertFalse([blob for blob in re.findall(r"[A-Za-z0-9+/=]{60,}", text)],
                         "the script must not carry a token literal")

    def test_it_refuses_the_mistakes_the_bridge_refuses(self):
        text = self._script()
        for guard in ("example", "yourdomain", "already served by a bridge",
                      "does not resolve yet"):
            self.assertIn(guard, text, f"{guard} guard is missing")

    def test_the_release_zip_ships_it(self):
        manifest = (pathlib.Path(HERE) / "tools" / "build_release.py").read_text(encoding="utf-8")
        self.assertIn("roblox-bridge/tools/start_named_tunnel.ps1", manifest,
                      "the curated release ZIP would ship without the script")


class TestTunnelPendingMessage(unittest.TestCase):
    """The startup banner must not contradict the flags the operator just passed."""

    NAMED_TOKEN = "eyJhIjoiY2Y4ZjQxY2EiLCJ0IjoiYWJjZGVmIn0="

    def test_withheld_named_tunnel_is_not_told_to_pass_the_hostname_it_has(self):
        import setup as bridge_setup
        message = bridge_setup.tunnel_pending_message({
            "state": "online", "named": True, "name": "mcp.mygame.dev",
            "publicUrl": None, "urlVerificationPending": True,
            "lastError": "Tunnel URL withheld: public /api/health did not confirm bridge 8.6.5",
            "health": {"probes": 1, "detail": "No address associated with hostname"},
            "version": "8.6.5",
        })
        self.assertIn("withheld", message)
        self.assertIn("Public Hostname", message)
        self.assertNotIn("Pass --tunnel-name", message)
        self.assertNotIn("mcp.mygame.dev", message, "the candidate URL stays unprinted")

    def test_named_tunnel_without_any_hostname_still_gets_the_flag(self):
        import setup as bridge_setup
        message = bridge_setup.tunnel_pending_message(
            {"state": "online", "named": True, "publicUrl": None})
        self.assertIn("Pass --tunnel-name", message)
        self.assertIn("clear TUNNEL_TOKEN", message)

    def test_live_status_of_a_named_manager_takes_the_withheld_path(self):
        import setup as bridge_setup
        import tunnel_manager
        tmp = tempfile.mkdtemp(prefix="arena-tunnel-pending-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        tunnel = tunnel_manager.TunnelManager(
            port=8077, flavor="cloudflared", binary=sys.executable,
            named_token=self.NAMED_TOKEN, name="mcp.mygame.dev", state_dir=tmp)
        tunnel.flavor = "cloudflared"
        tunnel.binary = sys.executable
        tunnel.state = "online"
        # The supervisor sets the candidate as soon as it launches the connector;
        # do the same here so the status snapshot looks like a connected tunnel
        # whose public health check has not passed yet.
        tunnel.candidate_url = tunnel.named_public_url
        status = tunnel.status()
        self.assertTrue(status["urlVerificationPending"])
        self.assertNotIn("Pass --tunnel-name", bridge_setup.tunnel_pending_message(status))


class TestTunnelTransportLimits(unittest.TestCase):
    """The endpoint's documented capabilities, not just whether it answers."""

    NAMED_TOKEN = TestTunnelMetricsChannel.NAMED_TOKEN

    def _manager(self, **kwargs):
        import tunnel_manager
        tmp = tempfile.mkdtemp(prefix="arena-tunnel-limits-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        flavor = kwargs.pop("flavor", "cloudflared")
        kwargs.setdefault("binary", sys.executable)
        kwargs.setdefault("state_dir", tmp)
        tunnel = tunnel_manager.TunnelManager(port=8077, flavor=flavor, **kwargs)
        tunnel.flavor = flavor
        tunnel.binary = sys.executable
        return tunnel

    def test_quick_tunnel_reports_documented_limits(self):
        tunnel = self._manager()
        status = tunnel.status()
        self.assertTrue(status["quickTunnel"])
        limits = status["limits"]
        self.assertFalse(limits["sse"])
        self.assertEqual(limits["maxInFlightRequests"], 200)
        self.assertFalse(limits["stableHostname"])
        self.assertFalse(limits["uptimeGuarantee"])
        self.assertIn("trycloudflare", limits["documented"])
        self.assertTrue(status["warnings"])
        self.assertIn("Server-Sent Events", status["warnings"][0])
        self.assertIn("named tunnel", status["warnings"][0])

    def test_named_and_ngrok_tunnels_do_not_claim_quick_tunnel_limits(self):
        named = self._manager(named_token=self.NAMED_TOKEN)
        status = named.status()
        self.assertFalse(status["quickTunnel"])
        self.assertEqual(status["limits"]["provider"], "cloudflare-named")
        self.assertTrue(status["limits"]["sse"])
        self.assertEqual(status["warnings"], [])

        ngrok = self._manager(flavor="ngrok")
        ngrok_status = ngrok.status()
        self.assertEqual(ngrok_status["limits"]["provider"], "ngrok")
        self.assertFalse(ngrok_status["quickTunnel"])

        external = self._manager(public_url="https://mcp.example.com")
        external_status = external.status()
        self.assertEqual(external_status["limits"]["provider"], "external")
        self.assertIsNone(external_status["limits"]["sse"])

        # Nothing requested and nothing detected: claim no provider's limits.
        idle = self._manager(flavor="auto")
        self.assertEqual(idle.status()["limits"]["provider"], "none")

    def test_placeholder_hostname_is_named_as_the_problem(self):
        placeholder = self._manager(
            named_token=TestTunnelMetricsChannel.NAMED_TOKEN, name="mcp.example.com")
        warnings = placeholder.status()["warnings"]
        self.assertTrue(any("documentation placeholder" in w for w in warnings), warnings)
        self.assertNotIn("mcp.example.com", json.dumps(warnings),
                         "a warning must not echo the hostname")
        real = self._manager(
            named_token=TestTunnelMetricsChannel.NAMED_TOKEN, name="mcp.mygame.dev")
        self.assertFalse([w for w in real.status()["warnings"]
                          if "documentation placeholder" in w])

    def test_doctor_warns_about_quick_tunnel_transport_limits(self):
        import server as bridge_server
        tmp = tempfile.mkdtemp(prefix="arena-doctor-limits-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        state = bridge_server.BridgeState(token="doctor-limits-token", state_dir=tmp)
        state.tunnel.flavor = "cloudflared"
        state.tunnel.state = "online"
        state.tunnel.public_url = "https://limits-check.trycloudflare.com"
        state.tunnel.health.update({"ok": True, "detail": "HTTP 200 (v8.6.5)"})
        checks = {c["id"]: c for c in state.tunnel_report()["doctor"]["checks"]}
        self.assertIn("tunnelLimits", checks)
        self.assertEqual(checks["tunnelLimits"]["status"], "warn")
        detail = checks["tunnelLimits"]["detail"]
        self.assertIn("Server-Sent Events", detail)
        self.assertIn("200", detail)
        self.assertIn("named tunnel", detail)
        # A warning never echoes the endpoint it is warning about.
        self.assertNotIn("limits-check", json.dumps(checks["tunnelLimits"]))

        named_state = bridge_server.BridgeState(token="doctor-limits-token",
                                                state_dir=tmp + "-named")
        self.addCleanup(lambda: shutil.rmtree(tmp + "-named", ignore_errors=True))
        named_state.tunnel.flavor = "cloudflared"
        named_state.tunnel.named_token = self.NAMED_TOKEN
        named_checks = {c["id"]: c for c in named_state.tunnel_report()["doctor"]["checks"]}
        self.assertEqual(named_checks["tunnelLimits"]["status"], "pass")


class TestToolsetsAndPresets(unittest.TestCase):
    """Bundle B: --toolsets filtering + launch presets + cost estimate."""

    def test_toolsets_filter_visible_tools(self):
        d = MCPDispatcherStub(toolsets="web")
        names = visible_names(d)
        self.assertTrue(names)
        self.assertTrue(set(names) <= set(mcp_core.TOOLSETS["web"]))

    def test_toolsets_union_and_estimate(self):
        d = MCPDispatcherStub(toolsets="qa,web")
        est = d.tool_list_estimate()
        self.assertEqual(est["totalTools"], len(mcp_core.TOOL_SPECS))
        self.assertEqual(est["tools"], len(visible_names(d)))
        self.assertGreater(est["approxTokens"], 0)
        expected = set(mcp_core.TOOLSETS["qa"]) | set(mcp_core.TOOLSETS["web"])
        self.assertEqual(set(visible_names(d)), expected)

    def test_toolsets_unknown_preset_rejected(self):
        with self.assertRaises(ValueError):
            mcp_core._normalize_toolsets("web,bogus")

    def test_every_toolset_reference_exists_in_catalog(self):
        catalog = {t["name"] for t in mcp_core.TOOL_SPECS}
        for preset, members in mcp_core.TOOLSETS.items():
            self.assertEqual(set(members) - catalog, set(), preset)

    def test_toolsets_intersect_with_defer_and_inspector(self):
        inspector = MCPDispatcherStub(toolsets="ops,core", read_only_via="inspector")
        names = visible_names(inspector)
        mutating = {"write_script", "set_properties", "multi_edit"}
        self.assertTrue(set(names).isdisjoint(mutating), names)

    def test_launch_preset_matrix(self):
        self.assertEqual(mcp_core.resolve_launch_preset("safe"), (True, "all"))
        self.assertEqual(mcp_core.resolve_launch_preset("balanced"), (False, "destructive"))
        self.assertEqual(mcp_core.resolve_launch_preset("full"), (False, "off"))
        # Explicit flags win over the preset.
        self.assertEqual(
            mcp_core.resolve_launch_preset("balanced", read_only=True), (True, "destructive"))
        self.assertEqual(
            mcp_core.resolve_launch_preset("full", require_confirm="all"), (False, "all"))
        with self.assertRaises(ValueError):
            mcp_core.resolve_launch_preset("yolo")


def MCPDispatcherStub(toolsets=None, defer_tools=False, read_only_via=None):
    client = StubClient()
    if read_only_via == "inspector":
        client.read_only = True
    return mcp_core.MCPDispatcher(client, toolsets=toolsets, defer_tools=defer_tools)


class TestSavePlace(unittest.TestCase):
    """Bundle C: save_place probe-first tool + mock dispatch."""

    def test_save_place_spec_exists_and_is_confirm_gated(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "save_place")
        self.assertFalse(spec["annotations"]["readOnlyHint"])
        self.assertIn("save_place", mcp_core.CONFIRM_GATED_TOOLS)

    def test_mock_save_place_roundtrip(self):
        import mock_studio
        studio = mock_studio.MockWorld()
        result = studio.execute({"type": "save_place", "payload": {}})
        self.assertTrue(result["ok"])
        self.assertTrue(result["saved"])


class TestCloudOutcomeUnknown(unittest.TestCase):
    """Bundle C: timed-out writes report outcome unknown, not a bare error."""

    def test_datastore_timeout_is_outcome_unknown(self):
        import urllib.error
        import urllib.request

        def boom(req, timeout=None):
            raise urllib.error.URLError("timed out")

        with mock.patch.object(urllib.request, "urlopen", boom):
            out = mcp_core.open_cloud_action_helper({
                "action": "datastore_set",
                "apiKey": "test-key",
                "universeId": 123,
                "datastoreName": "inv",
                "entryKey": "p1",
                "value": {"gold": 3},
            })
        self.assertEqual(out["outcome"], "unknown")
        self.assertIsNone(out["status"])
        self.assertGreater(out["retryAfterSeconds"], 0)
        self.assertIn("may or may not", out["detail"])

    def test_list_timeout_still_raises(self):
        import urllib.error
        import urllib.request

        def boom(req, timeout=None):
            raise urllib.error.URLError("timed out")

        with mock.patch.object(urllib.request, "urlopen", boom):
            with self.assertRaises(urllib.error.URLError):
                mcp_core.open_cloud_action_helper({
                    "action": "datastore_list",
                    "apiKey": "test-key",
                    "universeId": 123,
                    "datastoreName": "inv",
                })


class TestVersionSingleSource(unittest.TestCase):
    """Bundle extras: every Python stamp is _version.VERSION."""

    def test_python_stamps_import_the_single_source(self):
        import _version
        import auth_core
        import bus_core
        import confirm_gate
        import telemetry
        import tunnel_manager
        expected = _version.VERSION
        self.assertEqual(auth_core.AUTH_VERSION, expected)
        self.assertEqual(bus_core.BUS_VERSION, expected)
        self.assertEqual(confirm_gate.GATE_VERSION, expected)
        self.assertEqual(telemetry.TELEMETRY_VERSION, expected)
        self.assertEqual(tunnel_manager.TUNNEL_VERSION, expected)
        self.assertEqual(mcp_core.MCP_SERVER_VERSION, expected)
        import server as server_mod
        self.assertEqual(server_mod.VERSION, expected)


class TestSavePlaceV8(unittest.TestCase):
    """v8: save_place notes + official-style statuses."""
    spec = None

    def test_spec_accepts_note(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "save_place")
        self.assertIn("note", spec["inputSchema"]["properties"])

    def test_status_normalization_saved_and_unsupported(self):
        class SavedClient(StubClient):
            def submit_job(self, kind, payload, **kw):
                return {"status": "done", "result": {"ok": True, "saved": True,
                                                    "via": "test", "note": payload.get("note")}}
        out = mcp_core.execute_tool(SavedClient(), "save_place", {"note": "v8 hello"})
        self.assertEqual(out["status"], "Saved")

        class UnsupportedClient(StubClient):
            def submit_job(self, kind, payload, **kw):
                return {"status": "done", "result": {"ok": False,
                                                    "reason": "save_place_unsupported"}}
        out = mcp_core.execute_tool(UnsupportedClient(), "save_place", {})
        self.assertEqual(out["status"], "NeedsUserAction")

    def test_mock_echoes_note_and_status(self):
        import mock_studio
        result = mock_studio.MockWorld().execute(
            {"type": "save_place", "payload": {"note": "checkpoint 1"}})
        self.assertEqual(result["status"], "Saved")
        self.assertEqual(result["note"], "checkpoint 1")


class TestRecordPlaytestFrames(unittest.TestCase):
    """v8: bounded frame-sequence motion capture."""

    def test_spec_is_read_only_with_bounds(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "record_playtest_frames")
        self.assertTrue(spec["annotations"]["readOnlyHint"])
        self.assertEqual(spec["inputSchema"]["properties"]["frames"]["maximum"], 24)

    def test_helper_captures_manifested_frames(self):
        import mock_studio
        world = mock_studio.MockWorld()

        class Client(StubClient):
            state_dir = tempfile.mkdtemp(prefix="arena-frames-")

            def submit_job(self, kind, payload, **kw):
                return {"status": "done", "result": world.execute(
                    {"type": kind, "payload": payload})}

        self.addCleanup(lambda: shutil.rmtree(Client.state_dir, ignore_errors=True))
        out = mcp_core.record_playtest_frames_helper(
            Client(), {"frames": 2, "intervalMs": 0, "width": 320, "height": 180})
        self.assertTrue(out["ok"])
        self.assertEqual(out["frameCount"], 2)
        for entry in out["frames"]:
            self.assertEqual(len(entry["sha256"]), 64)
        self.assertTrue(out.get("savedDir"))
        self.assertEqual(out["dm"], "edit")


class TestWebhooksV8(unittest.TestCase):
    """v8: outbound webhooks (registry, validation, HMAC delivery, bus fire)."""

    def _state(self):
        import server as bridge_server
        tmp = tempfile.mkdtemp(prefix="arena-hooks-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return bridge_server.BridgeState(token="hook-test-token", state_dir=tmp)

    def test_add_list_remove_and_secret_masking(self):
        state = self._state()
        hook = state.webhook_add("https://hooks.example.test/x", ["task_completed"],
                                 secret="s3cr3t-value")
        listed = state.webhooks_list()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("s3cr3t-value", json.dumps(listed))
        self.assertTrue(listed[0]["secretSet"])
        self.assertTrue(state.webhook_remove(hook["id"]))
        self.assertFalse(state.webhook_remove(hook["id"]))
        self.assertEqual(state.webhooks_list(), [])

    def test_url_and_event_validation(self):
        state = self._state()
        with self.assertRaises(ValueError):
            state.webhook_add("http://evil.example.test/x", ["task_completed"])
        with self.assertRaises(ValueError):
            state.webhook_add("https://hooks.example.test/x", ["not_an_event"])
        # Loopback http is allowed for local development receivers.
        state.webhook_add("http://127.0.0.1:9999/hook", ["webhook_test"])
        self.assertEqual(len(state.webhooks_list()), 1)

    def test_persistence_roundtrip(self):
        state = self._state()
        state.webhook_add("https://hooks.example.test/x", ["tunnel_online"])
        import server as bridge_server
        reloaded = bridge_server.BridgeState(token="hook-test-token",
                                             state_dir=state.state_dir)
        self.assertEqual(len(reloaded.webhooks_list()), 1)

    def test_delivery_signs_body_and_bus_fire_maps_actions(self):
        import hashlib
        import hmac as hmac_mod
        import time
        import urllib.request
        state = self._state()
        state.webhook_add("https://hooks.example.test/x", ["task_completed"],
                          secret="signing-key")
        captured = {}

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = req.data
            return Resp()

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            queued = state.maybe_fire_bus_webhook(
                {"action": "task_complete", "taskId": "t-7"}, {"ok": True})
            self.assertEqual(queued, 1)
            self.assertEqual(state.maybe_fire_bus_webhook({"action": "post"}, {"ok": True}), 0)
            deadline = time.time() + 5
            while time.time() < deadline and "body" not in captured:
                time.sleep(0.05)
        self.assertIn("body", captured)
        expected = "sha256=" + hmac_mod.new(b"signing-key", captured["body"],
                                            hashlib.sha256).hexdigest()
        self.assertEqual(captured["headers"].get("x-arena-signature"), expected)
        self.assertEqual(captured["headers"].get("x-arena-event"), "task_completed")
        payload = json.loads(captured["body"].decode("utf-8"))
        self.assertEqual(payload["data"]["request"]["taskId"], "t-7")


class TestBridgeOpsFeedbackV8(unittest.TestCase):
    """v8: bridge_ops feedback + webhook proxy actions."""

    def _client(self, captured):
        client = object.__new__(mcp_core.BridgeClient)

        def fake_http(method, path, body=None, timeout=None):
            captured.update({"method": method, "path": path, "body": body})
            return {"ok": True}

        client._http_request = fake_http
        client.direct_dispatch = None  # force the HTTP path ops_action branches on
        return client

    def test_feedback_posts_to_operator_chat(self):
        captured = {}
        client = self._client(captured)
        out = client.ops_action({"action": "feedback", "message": "the door sticks"})
        self.assertTrue(out["ok"])
        self.assertEqual(captured["path"], "/api/chat")
        self.assertEqual(captured["body"]["sender"], "bridge-feedback")
        self.assertIn("the door sticks", captured["body"]["text"])

    def test_feedback_requires_message(self):
        client = self._client({})
        with self.assertRaises(ValueError):
            client.ops_action({"action": "feedback", "message": "  "})

    def test_webhook_actions_proxy(self):
        captured = {}
        client = self._client(captured)
        client.ops_action({"action": "webhook_add", "url": "https://h.example/x",
                           "events": ["task_created"], "secret": "k"})
        self.assertEqual(captured["path"], "/api/webhooks")
        self.assertEqual(captured["body"]["action"], "add")


class TestMcpAppsV81(unittest.TestCase):
    """v8.1: MCP Apps (SEP-1865) ui:// views + tool _meta + advertisement."""

    def test_ui_resources_registered_with_app_mime_type(self):
        ui = [r for r in mcp_core.RESOURCES if r["uri"].startswith("ui://")]
        self.assertEqual({r["uri"] for r in ui},
                         {"ui://arena/viewport.html", "ui://arena/workflow.html"})
        for entry in ui:
            self.assertEqual(entry["mimeType"], "text/html;profile=mcp-app")

    def test_ui_templates_are_self_contained_html5(self):
        for uri, html in mcp_core.UI_TEMPLATES.items():
            self.assertTrue(html.startswith("<!DOCTYPE html>"), uri)
            self.assertIn("postMessage", html, uri)
            self.assertIn("ui/initialize", html, uri)
            self.assertNotIn("http://", html, uri)
            self.assertNotIn("https://", html, uri)
            self.assertNotIn("src=", html, uri)

    def test_read_resource_serves_templates(self):
        for uri, html in mcp_core.UI_TEMPLATES.items():
            out = mcp_core.read_mcp_resource(StubClient(), uri)
            item = out["contents"][0]
            self.assertEqual(item["uri"], uri)
            self.assertEqual(item["mimeType"], "text/html;profile=mcp-app")
            self.assertEqual(item["text"], html)

    def test_tools_declare_ui_meta(self):
        expected = {
            "capture_viewport": "ui://arena/viewport.html",
            "record_playtest_frames": "ui://arena/viewport.html",
            "workflow_board": "ui://arena/workflow.html",
        }
        by_name = {t["name"]: t for t in mcp_core.TOOL_SPECS}
        for name, uri in expected.items():
            meta = by_name[name].get("_meta") or {}
            self.assertEqual((meta.get("ui") or {}).get("resourceUri"), uri, name)
            self.assertEqual((meta.get("ui") or {}).get("visibility"),
                             ["model", "app"], name)
        plain = by_name["get_studio_state"]
        self.assertNotIn("_meta", plain)

    def test_discover_and_capabilities_advertise_ui_extension(self):
        dispatcher = MCPDispatcherStub()
        disc = dispatcher.discover_result()
        names = [e["name"] for e in disc["extensions"]]
        self.assertIn(mcp_core.UI_EXTENSION_KEY, names)
        ui_entry = next(e for e in disc["extensions"]
                        if e["name"] == mcp_core.UI_EXTENSION_KEY)
        self.assertIn("text/html;profile=mcp-app", ui_entry["mimeTypes"])
        caps = dispatcher.capabilities(modern=True)
        self.assertEqual(caps["extensions"][mcp_core.UI_EXTENSION_KEY]["mimeTypes"],
                         ["text/html;profile=mcp-app"])


class TestCharacterNavigationV82(unittest.TestCase):
    """v8.2: built-in parity character_navigation (Humanoid:MoveTo leg)."""

    def test_spec_registered_gated_and_in_toolset(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "character_navigation")
        self.assertFalse(spec["annotations"]["readOnlyHint"])
        self.assertFalse(spec["annotations"]["destructiveHint"])
        self.assertIn("character_navigation", mcp_core.CONFIRM_GATED_TOOLS)
        self.assertEqual(mcp_core.JOB_KIND_TOOL["character_navigation"],
                         "character_navigation")
        self.assertIn("character_navigation", mcp_core.TOOLSETS["studio"])
        props = spec["inputSchema"]["properties"]
        self.assertEqual(props["speedMultiplier"]["default"], 1)

    def test_validation_requires_exactly_one_target(self):
        class NoCallClient(StubClient):
            def submit_job(self, kind, payload, **kw):
                raise AssertionError("submit_job must not be called on invalid input")

        bad_args = [
            {},
            {"targetPosition": {"x": 1, "y": 2, "z": 3}, "targetPath": "Workspace.Spawn"},
            {"targetPosition": {"x": 1, "y": 2}},
            {"targetPosition": {"x": "abc", "y": 2, "z": 3}},
            {"targetPath": "Workspace.Spawn", "speedMultiplier": "fast"},
            {"targetPath": "Workspace.Spawn", "timeoutSeconds": "later"},
        ]
        for args in bad_args:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    mcp_core.character_navigation_helper(NoCallClient(), args)

    def _mock_client(self, world):
        class Client(StubClient):
            def submit_job(self, kind, payload, **kw):
                return {"status": "done", "result": world.execute(
                    {"type": kind, "payload": payload})}
        return Client()

    def test_navigates_when_playtest_live_and_clamps_speed(self):
        import mock_studio
        world = mock_studio.MockWorld()
        world.playtest_running = True
        out = mcp_core.character_navigation_helper(
            self._mock_client(world),
            {"targetPath": "Workspace.SpawnLocation", "speedMultiplier": 99})
        self.assertTrue(out["ok"])
        self.assertTrue(out["arrived"])
        self.assertEqual(out["reason"], "arrived")
        self.assertEqual(out["speedMultiplier"], 8.0)
        self.assertEqual(out["targetPath"], "Workspace.SpawnLocation")

    def test_not_playing_is_honest(self):
        import mock_studio
        world = mock_studio.MockWorld()
        out = mcp_core.character_navigation_helper(
            self._mock_client(world), {"targetPosition": {"x": 1, "y": 2, "z": 3}})
        self.assertFalse(out["ok"])
        self.assertFalse(out["arrived"])
        self.assertEqual(out["reason"], "not_playing")
        self.assertTrue(any("start a playtest" in w for w in out["warnings"]))


class TestSearchAssetV83(unittest.TestCase):
    """v8.3: remote Creator Store search (Open Cloud, API key required)."""

    def _patch_transport(self, response=None, calls=None):
        from unittest import mock

        def fake(payload, api_key, timeout=30.0):
            if calls is not None:
                calls.append({"payload": payload, "api_key": api_key})
            return response or {"totalResults": 0, "creatorStoreAssets": []}

        return mock.patch.object(mcp_core, "_search_creator_store_http", fake)

    def test_spec_is_read_only(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "search_asset")
        self.assertTrue(spec["annotations"]["readOnlyHint"])
        self.assertTrue(mcp_core.is_tool_call_read_only("search_asset", {}))

    def test_requires_api_key(self):
        from unittest import mock

        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": ""}):
            with self.assertRaises(ValueError):
                mcp_core.search_asset_helper({"query": "castle"})

    def test_payload_shape_and_response_trimming(self):
        from unittest import mock

        calls = []
        response = {
            "totalResults": 7,
            "nextPageToken": "tok2",
            "creatorStoreAssets": [
                {"asset": {"id": 123, "name": "x" * 500},
                 "creator": {"name": "Builderman"}},
            ],
        }
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "test-key"}):
            with self._patch_transport(response, calls):
                out = mcp_core.search_asset_helper(
                    {"query": "castle", "maxPageSize": 500})
        self.assertEqual(len(calls), 1)
        payload = calls[0]["payload"]
        self.assertEqual(payload["searchCategoryType"], "Model")
        self.assertEqual(payload["query"], "castle")
        self.assertEqual(payload["maxPageSize"], 100)
        self.assertEqual(payload["searchView"], "Core")
        self.assertEqual(out["totalResults"], 7)
        self.assertEqual(out["nextPageToken"], "tok2")
        trimmed_name = out["assets"][0]["asset"]["name"]
        self.assertLess(len(trimmed_name), 500)
        self.assertTrue(trimmed_name.endswith("..."))

    def test_category_path_suppresses_asset_type(self):
        from unittest import mock

        calls = []
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "test-key"}):
            with self._patch_transport(calls=calls):
                mcp_core.search_asset_helper({"categoryPath": "audio", "assetType": "Model"})
        self.assertEqual(calls[0]["payload"]["categoryPath"], "audio")
        self.assertNotIn("searchCategoryType", calls[0]["payload"])

    def test_validation_rejects_bad_combinations_before_any_call(self):
        from unittest import mock

        calls = []
        bad = [
            {"query": "x", "userId": 1, "groupId": 2},
            {"query": "x", "minPriceCents": 10, "maxPriceCents": 5},
            {"query": "x", "minPriceCents": -1},
            {"query": "x", "sortCategory": "Cheapest"},
            {"query": "x", "pageNumber": 1, "pageToken": "tok"},
            {"query": "x", "userId": 0},
        ]
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "test-key"}):
            with self._patch_transport(calls=calls):
                for args in bad:
                    with self.subTest(args=args):
                        with self.assertRaises(ValueError):
                            mcp_core.search_asset_helper(args)
        self.assertEqual(calls, [])

    def test_zero_price_bound_is_legal(self):
        from unittest import mock

        calls = []
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "test-key"}):
            with self._patch_transport(calls=calls):
                mcp_core.search_asset_helper({"query": "free", "minPriceCents": 0, "maxPriceCents": 0})
        self.assertEqual(calls[0]["payload"]["minPriceCents"], 0)
        self.assertEqual(calls[0]["payload"]["maxPriceCents"], 0)


class TestUploadImageV83(unittest.TestCase):
    """v8.3: URL-batch image upload through the import_image pipeline."""

    def _patch_import(self, calls):
        from unittest import mock

        def fake_import(client, sub, peer_id=None):
            calls.append(dict(sub))
            if "bad" in sub["imageUrl"]:
                raise ValueError("boom: unreachable")
            return {"name": sub.get("name") or "stem",
                    "uri": "rbxasset://arena_assets/imported/stem.png",
                    "width": 8, "height": 8}

        return mock.patch.object(mcp_core, "import_image_helper", fake_import)

    def test_spec_gated_not_read_only(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "upload_image")
        self.assertFalse(spec["annotations"]["readOnlyHint"])
        self.assertIn("upload_image", mcp_core.CONFIRM_GATED_TOOLS)

    def test_validation(self):
        calls = []
        bad = [
            {},
            {"urls": []},
            {"urls": ["https://img.example.com/a.png"] * 11},
            {"urls": ["https://img.example.com/a.png"], "publishVia": "carrier-pigeon"},
            {"urls": [""]},
        ]
        with self._patch_import(calls):
            for args in bad:
                with self.subTest(args=args):
                    with self.assertRaises(ValueError):
                        mcp_core.upload_image_helper(StubClient(), args)
        self.assertEqual(calls, [])

    def test_mixed_batch_isolates_failures_and_dedupes_stems(self):
        from unittest import mock

        calls = []
        urls = [
            "https://img.example.com/icons/coin.png",
            "https://img.example.com/bad.png",
            "https://other.example.com/coin.png?size=2",
        ]
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": ""}):
            with self._patch_import(calls):
                out = mcp_core.upload_image_helper(StubClient(), {"urls": urls})
        self.assertTrue(out["ok"])
        self.assertEqual(out["uploaded"], 2)
        self.assertEqual(out["failed"], 1)
        self.assertEqual(set(out["byUrl"]), set(urls))
        self.assertFalse(out["byUrl"]["https://img.example.com/bad.png"]["ok"])
        self.assertEqual(calls[2].get("name"), "coin-2")

    def test_publish_via_defaults_from_env_key(self):
        from unittest import mock

        urls = ["https://img.example.com/a.png"]
        calls = []
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": ""}):
            with self._patch_import(calls):
                out = mcp_core.upload_image_helper(StubClient(), {"urls": urls})
        self.assertEqual(out["publishVia"], "none")
        self.assertEqual(calls[0]["publishVia"], "none")
        calls = []
        with mock.patch.dict(os.environ, {"ROBLOX_OPEN_CLOUD_API_KEY": "test-key"}):
            with self._patch_import(calls):
                out = mcp_core.upload_image_helper(StubClient(), {"urls": urls})
        self.assertEqual(out["publishVia"], "open_cloud")
        self.assertEqual(calls[0]["publishVia"], "open_cloud")


class TestHttpGetV83(unittest.TestCase):
    """v8.3: docs-scoped http_get (allowlist + keyword excerpts)."""

    TEXT = ("The root part must be anchored. " * 3
            + "Alpha beta GAMMA delta. "
            + ("filler sentence here. " * 40)
            + "Another GAMMA mention at the end.")

    def _patch_fetch(self, calls):
        from unittest import mock
        import webtools

        def fake_fetch(url, policy=None, **kw):
            calls.append(url)
            return {"ok": True, "url": url, "finalUrl": url, "status": 200,
                    "contentType": "text/html", "title": "Docs",
                    "text": self.TEXT, "textTruncated": False}

        return mock.patch.object(webtools, "fetch", fake_fetch)

    def test_spec_is_read_only(self):
        spec = next(t for t in mcp_core.TOOL_SPECS if t["name"] == "http_get")
        self.assertTrue(spec["annotations"]["readOnlyHint"])
        self.assertTrue(mcp_core.is_tool_call_read_only("http_get", {}))

    def test_allowlist_refuses_before_fetch(self):
        calls = []
        bad_urls = [
            "https://example.com/docs",
            "http://create.roblox.com/docs/x",
            "https://create.roblox.com.evil.example/docs",
            "not a url",
        ]
        with self._patch_fetch(calls):
            for url in bad_urls:
                with self.subTest(url=url):
                    with self.assertRaises(ValueError):
                        mcp_core.http_get_helper({"url": url})
        self.assertEqual(calls, [])

    def test_keyword_excerpts(self):
        calls = []
        with self._patch_fetch(calls):
            out = mcp_core.http_get_helper({
                "url": "https://create.roblox.com/docs/reference/engine/classes/Part",
                "query": "gamma",
            })
        self.assertEqual(out["matchCount"], 2)
        self.assertEqual(len(out["excerpts"]), 2)
        self.assertTrue(any("GAMMA" in e for e in out["excerpts"]))
        self.assertEqual(out["textChars"], len(self.TEXT))

    def test_full_text_cap(self):
        calls = []
        with self._patch_fetch(calls):
            out = mcp_core.http_get_helper({
                "url": "https://developer.roblox.com/en-us/api-reference/class/Part",
                "maxChars": 1000,
            })
        self.assertLessEqual(len(out["text"]), 1000)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["title"], "Docs")




class TestDeSlopProseV84(unittest.TestCase):
    """v8.4: tiered prose analysis inside de_slop_audit + knowledge wiring."""

    SLOP = (
        "Great question! Furthermore, let's delve into this seamless tapestry. "
        "It's not just a tool, it's a mindset. This may potentially help, "
        "highlighting its importance. I hope this helps!"
    )

    def test_tiered_categories_detected(self):
        out = mcp_core.analyze_prose_slop(self.SLOP)
        cats = {f["category"] for f in out["findings"]}
        for expected in ("sycophancy", "chatbot_residue", "focal_word",
                         "formal_transition", "binary_contrast",
                         "hedge_stack", "participial_tail"):
            self.assertIn(expected, cats, expected)
        self.assertGreaterEqual(out["tierHits"]["tier1"], 3)
        self.assertGreaterEqual(out["tierHits"]["tier2"], 2)
        self.assertEqual(out["verdict"], "clustered")
        formal = mcp_core.analyze_prose_slop("It is not just a rack, it is a habitat.")
        self.assertIn("binary_contrast", {f["category"] for f in formal["findings"]})

    def test_clean_text_passes(self):
        clean = ("The generator is offline. Flip the basement breaker and wait "
                 "ten seconds. Pump two pays for the elevator repair.")
        out = mcp_core.analyze_prose_slop(clean)
        self.assertEqual(out["weightedPoints"], 0)
        self.assertEqual(out["verdict"], "clean")
        self.assertEqual(out["findings"], [])

    def test_rule_of_three_needs_a_cluster(self):
        one = "Fast, simple, and powerful beats slow."
        self.assertNotIn("rule_of_three",
                         {f["category"] for f in mcp_core.analyze_prose_slop(one)["findings"]})
        three = ("Fast, simple, and powerful beats slow. "
                 "It is clear, consistent, and connected by design. "
                 "Quiet, sturdy, and honest work wins.")
        out = mcp_core.analyze_prose_slop(three)
        hits = [f for f in out["findings"] if f["category"] == "rule_of_three"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["count"], 3)

    def test_adverb_cluster(self):
        text = "This really truly genuinely simply works."
        out = mcp_core.analyze_prose_slop(text)
        self.assertIn("adverb_cluster", {f["category"] for f in out["findings"]})

    def test_sanitize_strips_leading_openers(self):
        res = mcp_core.sanitize_slop_text("Great question! The elevator needs power.")
        self.assertTrue(res["cleaned"].startswith("The elevator"))
        self.assertIn("slop_opener_stripped", res["issues"])
        self.assertTrue(res["openersStripped"])

    def test_helper_exposes_prose_summary(self):
        out = mcp_core.de_slop_audit_helper(
            StubClient(), {"texts": [self.SLOP], "includeStudio": False})
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["proseSummary"]["tierHits"]["tier1"], 3)
        self.assertEqual(out["proseSummary"]["verdict"], "clustered")
        self.assertIn("prose", out["sanitizedTexts"][0])

    def test_knowledge_files_and_entry_prompt_wiring(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        lexicon = (root / ".claude/skills/de-slop-and-visual-clarity/references"
                   "/prose-lexicon.md").read_text(encoding="utf-8")
        self.assertIn("Tier 1", lexicon)
        self.assertIn("delve", lexicon)
        structures = (root / ".claude/skills/de-slop-and-visual-clarity/references"
                      "/structures.md").read_text(encoding="utf-8")
        self.assertIn("False agency", structures)
        self.assertIn("Binary contrast", structures)
        entry_src = (root / "roblox-bridge/entry_prompts.py").read_text(encoding="utf-8")
        self.assertIn("DE-SLOPPER", entry_src)
        self.assertIn("prose-lexicon.md", entry_src)
        self.assertTrue((root / "roblox-bridge/docs/DE_SLOP.md").is_file())

class TestUiCodeSlopV85(unittest.TestCase):
    """v8.5: UI-structure + Luau-code de-slop inside de_slop_audit."""

    SLOP_CODE = (
        "-- 🚀 amazing system 💡\n"
        "local function neverUsed()\n"
        "end\n"
        "local s = \"Lorem ipsum dolor sit amet\"\n"
        "print(\"a\"); print(\"b\"); print(\"c\"); print(\"d\"); print(\"e\")\n"
        "while true do\n"
        "    local x = tick()\n"
        "end\n"
        "if false then print(\"dead\") end\n"
    )

    CLEAN_CODE = (
        "local RunService = game:GetService(\"RunService\")\n"
        "local function step()\n"
        "    return 1\n"
        "end\n"
        "while true do\n"
        "    step()\n"
        "    RunService.Heartbeat:Wait()\n"
        "end\n"
    )

    SLOP_SPEC = {
        "name": "SlopGui", "className": "ScreenGui", "children": [
            {"name": "BG", "className": "Frame",
             "properties": {"BackgroundColor3": {"__t": "Color3", "v": [1, 0, 1]}},
             "children": [
                 {"name": "G1", "className": "UIGradient"},
                 {"name": "G2", "className": "UIGradient"},
                 {"name": "T1", "className": "TextLabel",
                  "properties": {"Text": "🚀🔥 AMAZING DEAL BUY NOW CLICK HERE!!",
                                 "TextColor3": {"__t": "Color3", "v": [1, 1, 1]},
                                 "BackgroundColor3": {"__t": "Color3", "v": [0.95, 0.95, 0.95]},
                                 "TextSize": 9}},
                 {"name": "B1", "className": "TextButton",
                  "properties": {"Text": "TextButton",
                                 "Size": {"__t": "UDim2", "v": [0, 20, 0, 20]}}},
             ]},
        ],
    }

    CLEAN_SPEC = {
        "name": "Hud", "className": "ScreenGui", "children": [
            {"name": "Panel", "className": "Frame",
             "properties": {"BackgroundColor3": {"__t": "Color3", "v": [0.08, 0.09, 0.11]}},
             "children": [
                 {"name": "HP", "className": "TextLabel",
                  "properties": {"Text": "Health 80",
                                 "TextColor3": {"__t": "Color3", "v": [0.92, 0.94, 0.97]},
                                 "TextSize": 14}},
                 {"name": "Heal", "className": "TextButton",
                  "properties": {"Text": "Heal",
                                 "Size": {"__t": "UDim2", "v": [0, 120, 0, 40]}},
                  "children": [
                      {"name": "Icon", "className": "ImageLabel"},
                  ]},
             ]},
        ],
    }

    def test_code_tiers_detected(self):
        out = mcp_core.analyze_code_slop(self.SLOP_CODE, run_sanity=False)
        cats = {f["category"] for f in out["findings"]}
        for expected in ("placeholder_code", "empty_function_stub", "busy_loop_no_yield",
                         "emoji_in_code", "leftover_debug_prints", "dead_branch"):
            self.assertIn(expected, cats, expected)
        self.assertEqual(out["verdict"], "clustered")
        self.assertGreaterEqual(out["tierHits"]["tier1"], 3)

    def test_clean_code_passes(self):
        out = mcp_core.analyze_code_slop(self.CLEAN_CODE, run_sanity=False)
        self.assertEqual(out["weightedPoints"], 0)
        self.assertEqual(out["verdict"], "clean")

    def test_code_sanity_block_shape(self):
        out = mcp_core.analyze_code_slop("local x = 1\n", filename="t.lua")
        self.assertIn("backend", out["sanity"])
        self.assertIn("syntaxOk", out["sanity"])
        self.assertIn("undefinedGlobals", out["sanity"])

    def test_ui_structure_detected(self):
        out = mcp_core.analyze_ui_structure(self.SLOP_SPEC)
        cats = {f["category"] for f in out["findings"]}
        for expected in ("emoji_in_ui_text", "placeholder_copy", "unreadable_contrast",
                         "gradient_wash", "rainbow_neon_color", "tiny_tap_target", "tiny_text"):
            self.assertIn(expected, cats, expected)
        self.assertEqual(out["verdict"], "clustered")
        self.assertGreaterEqual(out["tierHits"]["tier1"], 3)

    def test_clean_ui_spec_passes(self):
        out = mcp_core.analyze_ui_structure(self.CLEAN_SPEC)
        self.assertEqual(out["weightedPoints"], 0)
        self.assertEqual(out["verdict"], "clean")

    def test_shipped_hud_prefab_has_no_tier1(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        hud = json.loads((root / "roblox-kit/prefabs/hud_modern_shell.json").read_text(encoding="utf-8"))
        tree = hud["tree"][0] if isinstance(hud.get("tree"), list) else hud.get("tree")
        out = mcp_core.analyze_ui_structure(tree)
        self.assertEqual(out["tierHits"]["tier1"], 0)

    def test_helper_code_and_ui_summaries(self):
        out = mcp_core.de_slop_audit_helper(
            StubClient(),
            {"codeTexts": [self.SLOP_CODE], "uiSpecs": [self.SLOP_SPEC], "includeStudio": False},
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["codeSummary"]["verdict"], "clustered")
        self.assertEqual(out["uiSummary"]["verdict"], "clustered")
        self.assertEqual(out["codeSummary"]["snippetsAnalyzed"], 1)
        self.assertEqual(out["uiSummary"]["treesAnalyzed"], 1)
        cats = {i for f in out["findings"] for i in f["issues"]}
        self.assertIn("busy_loop_no_yield", cats)
        self.assertIn("gradient_wash", cats)

    def test_knowledge_wiring_v85(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        ref = (root / ".claude/skills/de-slop-and-visual-clarity/references"
               "/ui-and-code-slop.md").read_text(encoding="utf-8")
        self.assertIn("busy_loop_no_yield", ref)
        self.assertIn("gradient_wash", ref)
        entry_src = (root / "roblox-bridge/entry_prompts.py").read_text(encoding="utf-8")
        self.assertIn("codeTexts", entry_src)
        self.assertIn("uiSpecs", entry_src)
        skill = (root / ".claude/skills/de-slop-and-visual-clarity/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("ui-and-code-slop.md", skill)


if __name__ == "__main__":
    unittest.main(verbosity=2)
