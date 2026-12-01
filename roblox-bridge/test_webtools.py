#!/usr/bin/env python3
"""Tests for `webtools.py` — the bridge-host web tools.

Every test is offline. A loopback HTTP server stands in for the internet, and the
policy is constructed directly with `_allowLoopback`, the one knob `load_policy`
never sets. The guards themselves (scheme, private ranges, link-local/metadata,
redirect hops, host allowlists) are then exercised against that server, including
a redirect aimed at the cloud metadata endpoint — the case the whole design is
about.

Kept out of `test_bridge_mcp.py` so the documented test count there does not move;
`make test` runs both.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import webtools  # noqa: E402
from mcp_core import BridgeClient, MCPDispatcher, TOOL_MAP, execute_tool, is_tool_call_read_only  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output clean
        pass

    def _send(self, body: bytes, status: int = 200, content_type: str = "text/plain; charset=utf-8",
              extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/text":
            self._send(b"hello from the test web")
        elif path == "/html":
            body = (
                b"<!doctype html><html><head><title>Widget Docs</title>"
                b"<style>.x{color:red}</style><script>alert('nope')</script></head>"
                b"<body><h1>Build a Widget</h1><p>Read the <a href='https://example.org/guide'>guide</a>.</p>"
                b"<ul><li>First step</li><li>Second step</li></ul></body></html>"
            )
            self._send(body, content_type="text/html; charset=utf-8")
        elif path == "/json":
            self._send(json.dumps({"name": "widget", "tags": ["a", "b"]}).encode(),
                       content_type="application/json")
        elif path == "/big":
            self._send(b"x" * 5000)
        elif path == "/missing":
            self._send(b"nope", status=404)
        elif path == "/redirect-ok":
            self._send(b"", status=302, extra={"Location": "/text"})
        elif path == "/redirect-metadata":
            self._send(b"", status=302, extra={"Location": "http://169.254.169.254/latest/meta-data/"})
        elif path == "/download.bin":
            self._send(b"binary-payload-0123456789", content_type="application/octet-stream")
        elif path == "/slow":
            time.sleep(1.5)
            self._send(b"late")
        else:
            self._send(b"unknown", status=404)

    def do_HEAD(self):
        self._send(b"hello from the test web")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self._send(json.dumps({"echo": body.decode("utf-8", "replace"),
                               "contentType": self.headers.get("Content-Type")}).encode(),
                   content_type="application/json")


def _local_policy(**overrides) -> dict:
    policy = webtools.load_policy({})  # defaults, no operator env leaking in
    policy.update({"_allowLoopback": True, "maxBytes": 4096, "timeoutSeconds": 2.0,
                   "maxRedirects": 3})
    policy.update(overrides)
    return policy


class WebTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.httpd.daemon_threads = True
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()


class TestPolicy(unittest.TestCase):
    def test_defaults_are_read_only_and_bounded(self):
        policy = webtools.load_policy({})
        self.assertEqual(policy["mode"], "read")
        self.assertEqual(policy["methods"], ["GET", "HEAD"])
        self.assertEqual(policy["maxBytes"], webtools.DEFAULT_MAX_BYTES)
        self.assertEqual(policy["allowHosts"], [])

    def test_write_mode_adds_the_state_changing_methods(self):
        policy = webtools.load_policy({"BRIDGE_WEB": "write"})
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            self.assertIn(method, policy["methods"])

    def test_an_unknown_mode_fails_closed(self):
        policy = webtools.load_policy({"BRIDGE_WEB": "everything"})
        self.assertEqual(policy["mode"], "off")
        self.assertFalse(policy["enabled"])
        self.assertIn("failing closed", policy["warning"])

    def test_caps_are_clamped_not_trusted(self):
        policy = webtools.load_policy({"BRIDGE_WEB_MAX_BYTES": "999999999",
                                       "BRIDGE_WEB_TIMEOUT": "900"})
        self.assertEqual(policy["maxBytes"], webtools.HARD_MAX_BYTES)
        self.assertEqual(policy["timeoutSeconds"], webtools.MAX_TIMEOUT)

    def test_host_policy_prefers_deny_and_matches_suffixes(self):
        policy = webtools.load_policy({"BRIDGE_WEB_ALLOW_HOSTS": "roblox.com, GitHub.com ",
                                       "BRIDGE_WEB_DENY_HOSTS": "evil.roblox.com"})
        self.assertTrue(webtools.host_allowed("docs.roblox.com", policy))
        self.assertTrue(webtools.host_allowed("roblox.com", policy))
        self.assertTrue(webtools.host_allowed("github.com", policy))
        self.assertFalse(webtools.host_allowed("evil.roblox.com", policy))
        self.assertFalse(webtools.host_allowed("notroblox.com", policy))
        self.assertFalse(webtools.host_allowed("example.org", policy))

    def test_report_leaks_no_secrets(self):
        report = webtools.policy_report(webtools.load_policy(
            {"BRIDGE_WEB": "write", "BRAVE_SEARCH_API_KEY": "super-secret-key"}))
        self.assertEqual(report["searchProviders"], ["brave"])
        self.assertNotIn("super-secret-key", json.dumps(report))


class TestHtmlConversion(unittest.TestCase):
    def test_text_drops_scripts_styles_and_keeps_prose(self):
        text = webtools.html_to_text(
            "<title>T</title><style>.x{}</style><script>alert(1)</script>"
            "<h1>Hello</h1><p>World &amp; friends</p>")
        self.assertIn("Hello", text)
        self.assertIn("World & friends", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("color", text)

    def test_markdown_keeps_headings_links_and_list_items(self):
        text = webtools.html_to_text(
            "<h2>Title</h2><p>See <a href='https://example.org/x'>the docs</a>.</p>"
            "<ul><li>One</li><li>Two</li></ul>", markdown=True)
        self.assertIn("## Title", text)
        self.assertIn("[the docs](https://example.org/x)", text)
        self.assertIn("- One", text)

    def test_javascript_links_are_not_links(self):
        text = webtools.html_to_text("<a href='javascript:alert(1)'>click</a>", markdown=True)
        self.assertIn("click", text)
        self.assertNotIn("javascript:", text)

    def test_title_is_extracted(self):
        self.assertEqual(webtools.page_title("<title> Widget &amp; Co </title>"), "Widget & Co")


class TestFetch(WebTestBase):
    def test_text_fetch_reports_status_hash_and_size(self):
        out = webtools.fetch(f"{self.base}/text", _local_policy())
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], 200)
        self.assertEqual(out["text"], "hello from the test web")
        self.assertEqual(out["sha256"], hashlib.sha256(b"hello from the test web").hexdigest())
        self.assertFalse(out["truncated"])

    def test_html_becomes_markdown_with_a_title(self):
        out = webtools.fetch(f"{self.base}/html", _local_policy(), fmt="markdown")
        self.assertTrue(out["ok"])
        self.assertEqual(out["title"], "Widget Docs")
        self.assertIn("# Build a Widget", out["text"])
        self.assertIn("[guide](https://example.org/guide)", out["text"])
        self.assertNotIn("alert", out["text"])

    def test_html_format_returns_markup(self):
        out = webtools.fetch(f"{self.base}/html", _local_policy(), fmt="html")
        self.assertIn("<h1>Build a Widget</h1>", out["text"])

    def test_json_is_parsed(self):
        out = webtools.fetch(f"{self.base}/json", _local_policy(), fmt="json")
        self.assertEqual(out["json"], {"name": "widget", "tags": ["a", "b"]})
        self.assertIn('"name": "widget"', out["text"])

    def test_body_cap_truncates_and_says_so(self):
        out = webtools.fetch(f"{self.base}/big", _local_policy(), max_bytes=1000)
        self.assertTrue(out["ok"])
        self.assertTrue(out["truncated"])
        self.assertEqual(out["bytes"], 1000)

    def test_http_error_is_data_not_an_exception(self):
        out = webtools.fetch(f"{self.base}/missing", _local_policy())
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 404)

    def test_head_returns_headers_only(self):
        out = webtools.fetch(f"{self.base}/text", _local_policy(), method="HEAD")
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "")

    def test_good_redirect_is_followed(self):
        out = webtools.fetch(f"{self.base}/redirect-ok", _local_policy())
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "hello from the test web")
        self.assertTrue(out["finalUrl"].endswith("/text"))

    def test_redirect_to_cloud_metadata_is_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/redirect-metadata", _local_policy())

    def test_timeout_is_reported_not_raised(self):
        out = webtools.fetch(f"{self.base}/slow", _local_policy(), timeout=0.3)
        self.assertFalse(out["ok"])
        self.assertIn("timed", out["error"].lower())

    def test_loopback_is_refused_without_the_test_hook(self):
        policy = _local_policy()
        policy["_allowLoopback"] = False
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/text", policy)

    def test_allowlist_blocks_an_otherwise_public_host(self):
        policy = _local_policy(allowHosts=["example.org"])
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/text", policy)

    def test_write_methods_need_write_mode(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/", _local_policy(), method="POST", body="x")

    def test_write_mode_posts_a_body(self):
        out = webtools.fetch(f"{self.base}/", _local_policy(mode="write", methods=["GET", "HEAD", "POST"]),
                             fmt="json", method="POST", body='{"hi": 1}',
                             headers={"Content-Type": "application/json"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["json"]["echo"], '{"hi": 1}')

    def test_hop_by_hop_headers_are_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/text", _local_policy(), headers={"Host": "evil.example"})

    def test_unknown_format_and_disabled_mode_are_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/text", _local_policy(), fmt="pdf")
        policy = _local_policy()
        policy["enabled"] = False
        policy["mode"] = "off"
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch(f"{self.base}/text", policy)

    def test_file_scheme_is_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.fetch("file:///etc/passwd", _local_policy())


class TestSearch(unittest.TestCase):
    DDG = (
        '<div class="result results_links">'
        '<h2 class="result__title"><a rel="nofollow" class="result__a" '
        'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fcreate.roblox.com%2Fdocs&amp;rut=abc">'
        'Roblox <b>Docs</b></a></h2>'
        '<a class="result__snippet" href="#">The official documentation for creators.</a>'
        '</div>'
        '<div class="result results_links">'
        '<h2 class="result__title"><a rel="nofollow" class="result__a" '
        'href="https://devforum.roblox.com/t/x">DevForum thread</a></h2>'
        '<a class="result__snippet" href="#">A thread about widgets.</a>'
        '</div>'
    )

    def test_duckduckgo_html_is_parsed_and_redirects_unwrapped(self):
        rows = webtools._ddg_results(self.DDG, 5)
        self.assertEqual([r["url"] for r in rows],
                         ["https://create.roblox.com/docs", "https://devforum.roblox.com/t/x"])
        self.assertEqual(rows[0]["title"], "Roblox Docs")
        self.assertIn("official documentation", rows[0]["snippet"])

    def test_limit_is_honoured(self):
        self.assertEqual(len(webtools._ddg_results(self.DDG, 1)), 1)

    def test_search_fails_closed_when_disabled(self):
        policy = webtools.load_policy({"BRIDGE_WEB": "off"})
        with self.assertRaises(webtools.WebPolicyError):
            webtools.search("roblox", policy)

    def test_search_without_a_query_is_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools.search("   ", webtools.load_policy({}))

    def test_a_keyed_provider_without_a_key_is_refused(self):
        with self.assertRaises(webtools.WebPolicyError):
            webtools._provider_call("brave", "roblox", 3, webtools.load_policy({}))


class TestDownload(WebTestBase):
    def test_download_writes_a_hashed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = webtools.download(f"{self.base}/download.bin",
                                    _local_policy(mode="write", methods=["GET", "HEAD"]),
                                    dest_dir=tmp)
            path = Path(out["path"])
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), b"binary-payload-0123456789")
            self.assertEqual(out["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertTrue(path.name.endswith(".bin"))

    def test_download_requires_write_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(webtools.WebPolicyError):
                webtools.download(f"{self.base}/download.bin", _local_policy(), dest_dir=tmp)

    def test_no_overwrite_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = _local_policy(mode="write")
            first = webtools.download(f"{self.base}/download.bin", policy, dest_dir=tmp)
            second = webtools.download(f"{self.base}/download.bin", policy, dest_dir=tmp)
            self.assertNotEqual(first["path"], second["path"])
            self.assertIn("-1", Path(second["path"]).name)
            third = webtools.download(f"{self.base}/download.bin", policy, dest_dir=tmp, overwrite=True)
            self.assertEqual(third["path"], first["path"])

    def test_names_cannot_escape_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = webtools.download(f"{self.base}/download.bin", _local_policy(mode="write"),
                                    dest_dir=tmp, filename="../../etc/passwd")
            self.assertEqual(Path(out["path"]).parent, Path(tmp))
            self.assertEqual(Path(out["path"]).read_bytes()[:6], b"binary")


class TestMcpWiring(unittest.TestCase):
    def test_the_three_web_tools_are_registered(self):
        for name in ("web_fetch", "web_search", "web_download"):
            self.assertIn(name, TOOL_MAP)
            self.assertIn("web", TOOL_MAP[name]["description"].lower())

    def test_annotations_match_read_only_semantics(self):
        self.assertTrue(TOOL_MAP["web_search"]["annotations"]["readOnlyHint"])
        self.assertFalse(TOOL_MAP["web_fetch"]["annotations"]["readOnlyHint"])
        self.assertFalse(TOOL_MAP["web_download"]["annotations"]["readOnlyHint"])

    def test_fetch_is_read_only_only_for_get_and_head(self):
        self.assertTrue(is_tool_call_read_only("web_fetch", {}))
        self.assertTrue(is_tool_call_read_only("web_fetch", {"method": "HEAD"}))
        self.assertFalse(is_tool_call_read_only("web_fetch", {"method": "POST"}))
        self.assertFalse(is_tool_call_read_only("web_download", {}))

    def test_a_read_only_inspector_sees_fetch_and_search_but_not_download(self):
        advertised = {t["name"] for t in MCPDispatcher(BridgeClient(read_only=True)).visible_tools()}
        self.assertIn("web_fetch", advertised)
        self.assertIn("web_search", advertised)
        self.assertNotIn("web_download", advertised)

    def test_execute_tool_routes_all_three_to_webtools(self):
        calls = []

        def fake_handle(name, args, policy=None):
            calls.append((name, args))
            return {"ok": True, "stub": name}

        original = webtools.handle
        webtools.handle = fake_handle
        try:
            for tool in ("web_fetch", "web_search", "web_download"):
                self.assertEqual(execute_tool(None, tool, {"url": "https://example.org",
                                                          "query": "q"})["stub"], tool)
        finally:
            webtools.handle = original
        self.assertEqual([c[0] for c in calls], ["web_fetch", "web_search", "web_download"])

    def test_policy_is_reported_by_the_bridge_state(self):
        import tempfile as _tempfile

        from server import BridgeState

        state = BridgeState(token="web-policy-token-000",
                            state_dir=_tempfile.mkdtemp(prefix="arena-web-policy-"))
        self.addCleanup(state._reaper_stop.set)
        web = state.policy_report()["web"]
        self.assertIn(web["mode"], ("off", "read", "write"))
        self.assertTrue(web["blockPrivateNetworks"])
        self.assertNotIn("token", json.dumps(web).lower())

    def test_web_flags_are_wired_into_the_server_cli(self):
        # `--web` is applied to the same environment `load_policy` reads, so the
        # flag and the enforcement cannot drift apart.
        out = subprocess.run([sys.executable, str(HERE / "server.py"), "--help"],
                             cwd=str(HERE), capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        for flag in ("--web", "--web-allow-host", "--web-deny-host", "--web-max-bytes"):
            self.assertIn(flag, out.stdout)
        src = (HERE / "server.py").read_text(encoding="utf-8")
        self.assertIn("BRIDGE_WEB_ALLOW_HOSTS", src)
        self.assertIn("BRIDGE_WEB_MAX_BYTES", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
