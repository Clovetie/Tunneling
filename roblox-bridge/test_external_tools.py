#!/usr/bin/env python3
"""Focused tests for the optional, curated browser/YouTube MCP aggregation."""
from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import urllib.parse
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import external_tools
from external_tools import ExternalToolError, ExternalToolHub, MCPStdioClient, SafeEgressProxy
from mcp_core import TOOL_MAP, is_tool_call_read_only


class _FakeProxy:
    url = "http://127.0.0.1:32123"

    def close(self):
        return None


class _FakeMCPClient:
    def __init__(self, *, image: bytes | None = None):
        self.calls = []
        self.image = image or (b"\x89PNG\r\n\x1a\n" + b"test")
        self.page_dimensions = (1280, 720)

    def list_tools(self):
        return {
            "browser_navigate", "browser_snapshot", "browser_take_screenshot",
            "browser_evaluate", "browser_run_code_unsafe",
            "get_transcript", "get_timed_transcript", "get_video_info", "get_available_languages",
        }

    def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "browser_evaluate":
            function = arguments.get("function", "")
            if "const expected" in function:
                result = {"expanded": True, "label": "Read more", "kind": "details"}
            elif "scrollWidth" in function:
                result = {"width": self.page_dimensions[0], "height": self.page_dimensions[1]}
            else:
                result = {
                    "url": "https://user:pass@example.org/page?token=do-not-return#access_token=fragment-secret",
                    "title": "Example Page",
                }
            return {"content": [{"type": "text", "text": json.dumps(result)}]}
        if name == "browser_take_screenshot":
            return {"content": [{"type": "image", "mimeType": "image/png",
                                  "data": base64.b64encode(self.image).decode("ascii")}]}
        if name == "browser_run_code_unsafe":
            return {"structuredContent": {"currentTime": 12.0, "duration": 100.0, "paused": True}}
        if name == "browser_snapshot":
            return {"content": [{"type": "text", "text": "heading: Example Page\nlink: Read more"}]}
        if name == "get_timed_transcript":
            return {"structuredContent": {
                "title": "Talk", "snippets": [{
                    "text": "caption https://example.org/?token=caption-secret", "start": 2.5, "duration": 1.0,
                }],
                "next_cursor": None,
            }}
        if name == "get_transcript":
            return {"structuredContent": {
                "title": "Talk", "transcript": "caption", "next_cursor": None,
                "privateField": "do-not-return",
            }}
        if name == "get_video_info":
            return {"structuredContent": {
                "title": "Talk", "duration": "2 minutes", "privateField": "do-not-return",
            }}
        return {"content": [{"type": "text", "text": "ok"}]}

    def close(self):
        return None


class _FakeHTTPResponse:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _size=-1):
        return self.body


class _FakeOpener:
    def __init__(self, response: _FakeHTTPResponse):
        self.response = response
        self.request = None
        self.timeout = None

    def open(self, request, timeout=None):
        self.request = request
        self.timeout = timeout
        return self.response


class ExternalToolCatalogTests(unittest.TestCase):
    def test_external_tools_are_namespaced_and_read_only(self):
        names = {
            "browser_open", "browser_read", "browser_expand", "browser_screenshot",
            "youtube_search", "youtube_video_info", "youtube_get_transcript",
            "youtube_get_timed_transcript", "youtube_video_frame",
        }
        self.assertTrue(names.issubset(TOOL_MAP))
        for name in names:
            self.assertTrue(TOOL_MAP[name]["annotations"]["readOnlyHint"], name)
            self.assertTrue(is_tool_call_read_only(name, {}), name)
            self.assertFalse(TOOL_MAP[name]["inputSchema"].get("additionalProperties", True), name)
        from mcp_core import execute_tool, validate_arguments
        self.assertEqual(validate_arguments(TOOL_MAP["browser_expand"]["inputSchema"], {"label": "Read more"}), "")
        self.assertTrue(validate_arguments(TOOL_MAP["browser_expand"]["inputSchema"], {}))
        with mock.patch("external_tools.execute_external_tool", return_value={"ok": True}) as execute:
            self.assertEqual(execute_tool(None, "browser_open", {"url": "https://example.org"}), {"ok": True})
        execute.assert_called_once_with("browser_open", {"url": "https://example.org"})

    def test_url_parser_rejects_credentials_and_non_youtube_hosts(self):
        hub = ExternalToolHub(browser_client=_FakeMCPClient(), proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            with self.assertRaisesRegex(ExternalToolError, "embedded credentials"):
                hub._validate_public_url("https://user:pass@example.org/")
            with self.assertRaisesRegex(ExternalToolError, "must point to"):
                hub._youtube_video_id("https://example.org/watch?v=abcdefghijk")
            video_id, canonical = hub._youtube_video_id("https://youtu.be/abcdefghijk?t=12")
        self.assertEqual(video_id, "abcdefghijk")
        self.assertEqual(canonical, "https://www.youtube.com/watch?v=abcdefghijk")

    def test_url_redaction_drops_credentials_and_sensitive_fragment_values(self):
        redacted = external_tools._redact_url(
            "https://user:pass@example.org/path?token=query-secret#access_token=fragment-secret"
        )
        self.assertEqual(
            redacted,
            "https://example.org/path?token=%3Credacted%3E#access_token=%3Credacted%3E",
        )
        self.assertNotIn("query-secret", redacted)
        self.assertNotIn("fragment-secret", redacted)
        self.assertNotIn("user:pass", redacted)

    def test_url_parser_rejects_nonstandard_ports_and_bad_ids(self):
        hub = ExternalToolHub(browser_client=_FakeMCPClient(), proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            with self.assertRaisesRegex(ExternalToolError, "standard HTTP"):
                hub._validate_public_url("https://example.org:8443/")
            with self.assertRaisesRegex(ExternalToolError, "11-character"):
                hub._youtube_video_id("https://www.youtube.com/watch?v=too-short")

    def test_browser_frame_is_timestamped_and_returns_native_png(self):
        client = _FakeMCPClient()
        hub = ExternalToolHub(browser_client=client, proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            result = hub.execute("youtube_video_frame", {
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "timestampSeconds": 12,
            })
        self.assertTrue(result["ok"])
        self.assertEqual(result["videoId"], "abcdefghijk")
        self.assertEqual(result["actualTimestampSeconds"], 12.0)
        self.assertIn("_mcp_image_png_b64", result)
        call_names = [name for name, _args in client.calls]
        self.assertEqual(call_names, ["browser_navigate", "browser_run_code_unsafe", "browser_take_screenshot", "browser_evaluate"])
        code = next(args["code"] for name, args in client.calls if name == "browser_run_code_unsafe")
        self.assertIn("targetSeconds = 12.0", code)
        self.assertNotIn("function(", code)
        self.assertNotIn("token=do-not-return", result["url"])
        hub.close()

    def test_browser_read_and_screenshot_return_bounded_untrusted_content(self):
        client = _FakeMCPClient()
        hub = ExternalToolHub(browser_client=client, proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            opened = hub.execute("browser_open", {"url": "https://example.org/page"})
        self.assertEqual(opened["title"], "Example Page")
        self.assertNotIn("do-not-return", opened["url"])
        self.assertNotIn("user:pass", opened["url"])
        self.assertNotIn("fragment-secret", opened["url"])
        read = hub.execute("browser_read", {"maxChars": 1000})
        self.assertIn("heading: Example Page", read["text"])
        shot = hub.execute("browser_screenshot", {"fullPage": False})
        self.assertTrue(shot["imageCaptured"])
        self.assertEqual(shot["mimeType"], "image/png")
        full_page = hub.execute("browser_screenshot", {"fullPage": True})
        self.assertTrue(full_page["imageCaptured"])
        client.page_dimensions = (20_000, 20_000)
        with self.assertRaisesRegex(ExternalToolError, "pixel limit"):
            hub.execute("browser_screenshot", {"fullPage": True})
        hub.close()

    def test_browser_expand_only_targets_an_exact_disclosure_label(self):
        client = _FakeMCPClient()
        hub = ExternalToolHub(browser_client=client, proxy=_FakeProxy())
        result = hub.execute("browser_expand", {"label": "Read   more"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["expanded"], "Read more")
        self.assertIn("heading: Example Page", result["text"])
        evaluations = [args["function"] for name, args in client.calls if name == "browser_evaluate"]
        self.assertIn('const expected = "Read more";', evaluations[0])
        self.assertIn("target.click()", evaluations[0])
        self.assertNotIn("do-not-return", result["url"])
        hub.close()

    def test_youtube_search_requires_environment_key_without_echoing_it(self):
        hub = ExternalToolHub(proxy=_FakeProxy())
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ExternalToolError, "YOUTUBE_API_KEY") as caught:
                hub.execute("youtube_search", {"query": "Roblox Studio MCP"})
        self.assertNotIn("secret", str(caught.exception).lower())
        hub.close()

    def test_youtube_search_uses_public_api_and_does_not_return_key(self):
        body = json.dumps({"items": [{
            "id": {"videoId": "abcdefghijk"},
            "snippet": {"title": "A public talk", "channelTitle": "Channel", "publishedAt": "2026-12-01T00:00:00Z",
                        "description": "Details", "thumbnails": {"high": {"url": "https://i.ytimg.com/thumb.jpg"}}},
        }]}).encode()
        opener = _FakeOpener(_FakeHTTPResponse(body))
        hub = ExternalToolHub(proxy=_FakeProxy())
        with mock.patch.dict(os.environ, {"YOUTUBE_API_KEY": "secret-test-key"}, clear=True), \
             mock.patch("external_tools.urllib.request.build_opener", return_value=opener), \
             mock.patch.object(hub, "_validate_public_url", side_effect=lambda value: value):
            result = hub.execute("youtube_search", {"query": "public research", "maxResults": 2})
        self.assertEqual(result["resultCount"], 1)
        self.assertEqual(result["results"][0]["videoId"], "abcdefghijk")
        self.assertNotIn("secret-test-key", json.dumps(result))
        self.assertIn("secret-test-key", opener.request.full_url)
        self.assertEqual(opener.timeout, 20)
        hub.close()

    def test_public_video_info_and_plain_transcript_use_bounded_allowlisted_fields(self):
        client = _FakeMCPClient()
        hub = ExternalToolHub(youtube_client=client, proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            info = hub.execute("youtube_video_info", {"url": "https://youtu.be/abcdefghijk"})
            transcript = hub.execute("youtube_get_transcript", {
                "url": "https://www.youtube.com/watch?v=abcdefghijk", "lang": "en",
            })
        self.assertEqual(info["title"], "Talk")
        self.assertEqual(info["duration"], "2 minutes")
        self.assertNotIn("privateField", info)
        self.assertEqual(transcript["transcript"], "caption")
        self.assertIsNone(transcript["nextCursor"])
        self.assertNotIn("privateField", transcript)
        self.assertEqual([name for name, _args in client.calls], ["get_video_info", "get_transcript"])
        hub.close()

    def test_timestamped_transcript_normalizes_cursor_and_url(self):
        client = _FakeMCPClient()
        hub = ExternalToolHub(youtube_client=client, proxy=_FakeProxy())
        with mock.patch("webtools._guard_url", side_effect=lambda url, _policy: url):
            result = hub.execute("youtube_get_timed_transcript", {
                "url": "https://www.youtube.com/shorts/abcdefghijk", "lang": "th", "nextCursor": 10,
            })
        self.assertEqual(result["videoId"], "abcdefghijk")
        self.assertEqual(result["url"], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertIsNone(result["nextCursor"])
        self.assertNotIn("caption-secret", json.dumps(result))
        call_name, call_args = client.calls[0]
        self.assertEqual(call_name, "get_timed_transcript")
        self.assertEqual(call_args["lang"], "th")
        self.assertEqual(call_args["next_cursor"], 10)
        hub.close()

    def test_safe_proxy_rejects_private_ips_and_non_youtube_posts(self):
        proxy = SafeEgressProxy()
        try:
            for address in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "ff02::1", "64:ff9b::7f00:1"):
                with self.subTest(address=address), self.assertRaisesRegex(ExternalToolError, "non-public IPs"):
                    proxy._public_addresses(address, 443)
            self.assertTrue(proxy._youtube_read_post_allowed("www.youtube.com", "/youtubei/v1/player"))
            self.assertFalse(proxy._youtube_read_post_allowed("www.youtube.com", "/youtubei/v1/videos"))
            self.assertFalse(proxy._youtube_read_post_allowed("example.org", "/youtubei/v1/player"))
            host, port = urllib.parse.urlsplit(proxy.url).hostname, urllib.parse.urlsplit(proxy.url).port
            connection = http.client.HTTPConnection(host, port, timeout=2)
            connection.request("POST", "http://example.org/account/change", body=b"action=follow")
            response = connection.getresponse()
            self.assertEqual(response.status, 405)
            response.read()
            connection.close()
        finally:
            proxy.close()


class MCPStdioClientTests(unittest.TestCase):
    def test_jsonl_initialize_list_and_tool_call(self):
        with tempfile.TemporaryDirectory(prefix="arena-mcp-test-") as folder:
            script = Path(folder) / "fake_server.py"
            script.write_text(
                "import json,sys\n"
                "for line in sys.stdin:\n"
                " m=json.loads(line)\n"
                " if 'id' not in m: continue\n"
                " method=m.get('method')\n"
                " if method=='initialize': result={'protocolVersion':'2025-06-18','capabilities':{'tools':{}},'serverInfo':{'name':'fake','version':'1'}}\n"
                " elif method=='tools/list': result={'tools':[{'name':'echo'}]}\n"
                " elif method=='tools/call': result={'isError':False,'content':[{'type':'text','text':'ok'}]}\n"
                " else: result={}\n"
                " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':result}),flush=True)\n",
                encoding="utf-8",
            )
            client = MCPStdioClient(
                [sys.executable, "-u", str(script)], env={"PATH": os.environ.get("PATH", "")},
                cwd=folder, timeout_seconds=5, server_label="fake sidecar",
            )
            try:
                self.assertEqual(client.list_tools(), {"echo"})
                result = client.call_tool("echo", {"message": "hello"})
                self.assertEqual(result["content"][0]["text"], "ok")
            finally:
                client.close()

    def test_child_environment_filters_user_secrets_and_proxy_is_explicit(self):
        hub = ExternalToolHub()
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
            "YOUTUBE_API_KEY": "do-not-inherit", "BRIDGE_TOKEN": "also-secret", "NODE_OPTIONS": "--require evil.js",
            "PATH": "/bin", "HOME": "/operator-home", "USERPROFILE": "/operator-profile",
        }, clear=True):
            env = hub._child_environment(Path(folder), "http://127.0.0.1:12345", browser=True)
            if os.name == "nt":
                browser_root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            elif sys.platform == "darwin":
                browser_root = Path.home() / "Library" / "Caches"
            else:
                browser_root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
            expected_browser_cache = str((browser_root / "ms-playwright").resolve())
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:12345")
        self.assertNotEqual(env["NPM_CONFIG_USERCONFIG"], env["NPM_CONFIG_GLOBALCONFIG"])
        self.assertEqual(env["HOME"], folder)
        self.assertEqual(env["USERPROFILE"], folder)
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], expected_browser_cache)
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
            "PLAYWRIGHT_BROWSERS_PATH": "shared-browser-cache",
        }):
            custom = hub._child_environment(Path(folder), "http://127.0.0.1:12345", browser=True)
        self.assertEqual(custom["PLAYWRIGHT_BROWSERS_PATH"], str((Path.cwd() / "shared-browser-cache").resolve()))
        self.assertNotIn("YOUTUBE_API_KEY", env)
        self.assertNotIn("BRIDGE_TOKEN", env)
        self.assertNotIn("NODE_OPTIONS", env)
        hub.close()


if __name__ == "__main__":
    unittest.main()
