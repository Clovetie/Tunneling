"""--compact tool-result rendering (pattern from Chrrxs/robloxstudio-mcp).

Compact mode shortens the *text* block of a tool result (long strings and
lists capped, JSON without indentation) while `structuredContent` always
carries the complete result. Default off; `BRIDGE_COMPACT=1` or an explicit
flag turns it on. These tests drive the dispatcher with a stub client, so no
Studio peer or port is needed.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import mcp_core  # noqa: E402  (sys.path setup above, same pattern as sibling test files)


class StubClient:
    read_only = False

    def bus_action(self, payload):
        return {}


def big_result():
    return {
        "ok": True,
        "blob": "x" * 20000,
        "items": ["item-%d-" % i + "y" * 50 for i in range(150)],
    }


class TestCompactToolText(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        text = json.dumps({"ok": True, "note": "short"})
        self.assertEqual(mcp_core.compact_tool_text(text), text)

    def test_long_json_is_capped_and_marked(self):
        text = json.dumps(big_result(), indent=2)
        out = mcp_core.compact_tool_text(text)
        self.assertLess(len(out), len(text) // 2)
        parsed = json.loads(out)  # still valid JSON
        self.assertEqual(parsed["_compact"]["originalChars"], len(text))
        self.assertIn("omitted by --compact", parsed["blob"])
        self.assertEqual(len(parsed["items"]), 101)  # 100 kept + omission marker
        self.assertIn("more items omitted", parsed["items"][-1])

    def test_long_plain_text_truncates_with_marker(self):
        text = "plain output line\n" * 2000
        out = mcp_core.compact_tool_text(text)
        self.assertTrue(out.startswith("plain output line"))
        self.assertIn("[compact: truncated", out)
        self.assertIn("restart without --compact", out)


class TestCompactDispatcher(unittest.TestCase):
    def _invoke(self, dispatcher, data):
        with mock.patch.object(mcp_core, "execute_tool", return_value=dict(data)):
            return dispatcher._invoke_tool("compact_probe", {})

    def test_off_by_default(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient())
        self.assertFalse(dispatcher.compact)
        result = self._invoke(dispatcher, big_result())
        self.assertEqual(result["content"][0]["text"],
                         json.dumps({**big_result(), "warnings": []}, indent=2))

    def test_on_shortens_text_only(self):
        data = big_result()
        with mock.patch.object(mcp_core, "execute_tool", return_value=dict(data)):
            off = mcp_core.MCPDispatcher(StubClient(), compact=False)._invoke_tool("compact_probe", {})
            on = mcp_core.MCPDispatcher(StubClient(), compact=True)._invoke_tool("compact_probe", {})
        # structuredContent is the full result in both modes (execute_tool adds
        # ok/warnings defaults, identically for both calls).
        self.assertEqual(on["structuredContent"], off["structuredContent"])
        self.assertEqual(len(on["structuredContent"]["blob"]), 20000)
        self.assertLess(len(on["content"][0]["text"]), len(off["content"][0]["text"]) // 2)
        json.loads(on["content"][0]["text"])  # text block stays valid JSON

    def test_image_block_is_never_compacted(self):
        data = big_result()
        data["_mcp_image_png_b64"] = "AAAA"
        dispatcher = mcp_core.MCPDispatcher(StubClient(), compact=True)
        result = self._invoke(dispatcher, data)
        self.assertEqual(result["content"][0]["type"], "image")
        self.assertEqual(result["content"][0]["data"], "AAAA")
        text = result["content"][1]["text"]
        self.assertLess(len(text), 8000)

    def test_local_ops_path_is_compacted(self):
        dispatcher = mcp_core.MCPDispatcher(StubClient(), compact=True)
        dispatcher._local_ops = lambda name, args: big_result()
        result = dispatcher._invoke_tool("compact_probe", {})
        self.assertLess(len(result["content"][0]["text"]), 8000)
        self.assertEqual(len(result["structuredContent"]["blob"]), 20000)

    def test_env_fallback_and_explicit_override(self):
        with mock.patch.dict(os.environ, {"BRIDGE_COMPACT": "1"}):
            self.assertTrue(mcp_core.MCPDispatcher(StubClient()).compact)
            self.assertFalse(mcp_core.MCPDispatcher(StubClient(), compact=False).compact)
        with mock.patch.dict(os.environ, {"BRIDGE_COMPACT": "0"}):
            self.assertFalse(mcp_core.MCPDispatcher(StubClient()).compact)
            self.assertTrue(mcp_core.MCPDispatcher(StubClient(), compact=True).compact)


class TestCompactBridgeState(unittest.TestCase):
    def _state(self, **kw):
        import server as bridge_server
        tmp = tempfile.mkdtemp(prefix="arena-compact-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        return bridge_server.BridgeState(token="compact-test-token", state_dir=tmp, **kw)

    def test_flag_reaches_dispatcher(self):
        state = self._state(compact=True)
        self.assertTrue(state.compact)
        self.assertTrue(state.mcp_dispatcher.compact)

    def test_env_fallback(self):
        with mock.patch.dict(os.environ, {"BRIDGE_COMPACT": "true"}):
            state = self._state()
        self.assertTrue(state.compact)
        self.assertTrue(state.mcp_dispatcher.compact)


if __name__ == "__main__":
    unittest.main(verbosity=2)
