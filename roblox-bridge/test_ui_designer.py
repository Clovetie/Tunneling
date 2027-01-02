#!/usr/bin/env python3
"""Offline regression coverage for the UI Designer and Developer time panel."""

from __future__ import annotations

import base64
import copy
import os
import tempfile
import unittest
from unittest import mock

import developer_time
import ui_designer
from mcp_core import check_luau_source, execute_tool, is_tool_call_read_only


class FakeStudio:
    def __init__(self, connected=True):
        self.connected = connected
        self.jobs = []

    def health(self):
        return {"studio_connected": self.connected}

    def submit_job(self, job_type, payload, **kwargs):
        self.jobs.append((job_type, payload, kwargs))
        return {"status": "done", "result": {"created": ["StarterGui.DesignerGui"]}}


class TestUIDesigner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="arena-ui-designer-test-")
        self.addCleanup(self.temp.cleanup)
        patch = mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": self.temp.name})
        patch.start()
        self.addCleanup(patch.stop)
        ui_designer._rasterize_cached.cache_clear()

    def test_prompt_layout_preview_and_json_round_trip(self):
        generated = ui_designer.handle_request(None, {
            "action": "generate", "prompt": "A dark shop screen with a glowing card and a coin reward", "save": True,
        })
        self.assertTrue(generated["ok"])
        document = generated["document"]
        self.assertGreaterEqual(len(document["layers"]), 7)
        self.assertTrue(any(layer["animation"]["preset"] == "coinShower" for layer in document["layers"]))

        preview = ui_designer.handle_request(None, {"action": "preview", "documentId": document["id"], "includeRaster": True})
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["screenGuiTree"]["className"], "ScreenGui")
        self.assertIn("DesignerLogic", [child["name"] for child in preview["screenGuiTree"]["children"]])
        self.assertIn("playLayerAnimation", preview["logicSource"])
        self.assertIn('playLayerAnimation(findLayer("Title")', preview["logicSource"])
        self.assertIn('playLayerAnimation(findLayer("RewardLabel")', preview["logicSource"])
        self.assertGreater(preview["rasterizedCount"], 0)
        for item in preview["rasterized"]:
            self.assertTrue(item["dataUri"].startswith("data:image/png;base64,"))
            self.assertTrue(base64.b64decode(item["dataUri"].split(",", 1)[1]).startswith(b"\x89PNG"))

        exported = ui_designer.handle_request(None, {"action": "export", "documentId": document["id"], "format": "json"})
        luau_export = ui_designer.handle_request(None, {"action": "export", "documentId": document["id"], "format": "luau"})
        self.assertEqual(luau_export["format"], "luau")
        self.assertEqual(luau_export["logicSource"], luau_export["luau"])
        self.assertIn("playLayerAnimation", luau_export["logicSource"])
        custom_luau_export = ui_designer.handle_request(None, {
            "action": "export", "documentId": document["id"], "format": "luau", "parent": "StarterGui.Group",
        })
        self.assertIn('player:WaitForChild("PlayerGui"):WaitForChild("Group"):WaitForChild("DesignerGui")',
                      custom_luau_export["luau"])
        imported = ui_designer.handle_request(None, {"action": "import", "json": exported["json"]})
        self.assertEqual(imported["document"]["layers"], document["layers"])
        self.assertEqual(ui_designer.list_documents()["total"], 1)

        unsafe = copy.deepcopy(document)
        unsafe_layer = next(layer for layer in unsafe["layers"] if layer["id"] == "card")
        unsafe_layer["type"] = "ImageLabel"
        unsafe_layer["image"] = "rbxasset://../../secret"
        with self.assertRaises(ValueError):
            ui_designer.normalize_document(unsafe)

        animation_only = ui_designer.layout_from_prompt("A simple menu screen")
        animation_only["logicBlocks"] = []
        for layer in animation_only["layers"]:
            layer["logic"] = []
        animation_source = ui_designer.generate_logic_source(animation_only)
        self.assertIn("playLayerAnimation", animation_source)
        animation_tree, _ = ui_designer.build_screen_gui(animation_only)
        self.assertIn("DesignerLogic", [child["name"] for child in animation_tree["children"]])

    def test_logic_compiles_and_send_uses_build_and_image_jobs(self):
        document = ui_designer.layout_from_prompt("A shop screen with a button that opens the shop")
        action = next(layer for layer in document["layers"] if layer["id"] == "action")
        action["effects"] = [{"type": "blur", "value": 6}]
        document["logicBlocks"] = [{
            "id": "text_update", "trigger": "on_start",
            "actions": [{"action": "setText", "target": "action", "value": "Hello"}],
        }]
        studio = FakeStudio()
        image_calls = []

        def fake_image(client, args, peer_id=None):
            image_calls.append(args)
            return {"uri": "rbxassetid://123456"}

        with mock.patch("mcp_core.import_image_helper", side_effect=fake_image):
            result = execute_tool(studio, "ui_designer", {"action": "send", "document": document})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["installedInStudio"])
        self.assertEqual(result["rasterizedApplied"], result["rasterizedCount"])
        self.assertEqual(studio.jobs[0][0], "build")
        self.assertEqual(studio.jobs[0][1]["parent"], "StarterGui")
        self.assertTrue(image_calls)
        self.assertTrue(all(call["publishVia"] == "none" for call in image_calls))
        self.assertTrue(result["buildSucceeded"])
        self.assertIn("MouseButton1Click", result["logicSource"])
        self.assertIn("target.Visible", result["logicSource"])
        self.assertIn("textTarget.Text", result["logicSource"])

        custom_studio = FakeStudio()
        first_custom_image = len(image_calls)
        custom_result = ui_designer.send_to_studio(
            custom_studio, {"document": document, "parent": "StarterGui.Group"}, image_importer=fake_image,
        )
        self.assertTrue(custom_result["ok"], custom_result)
        self.assertEqual(custom_studio.jobs[0][1]["parent"], "StarterGui.Group")
        self.assertTrue(all(call["targetPath"].startswith("StarterGui.Group.DesignerGui.")
                            for call in image_calls[first_custom_image:]))
        self.assertIn('player:WaitForChild("PlayerGui"):WaitForChild("Group"):WaitForChild("DesignerGui")',
                      custom_result["logicSource"])

        tree = studio.jobs[0][1]["tree"][0]
        self.assertTrue(any(child["className"] == "LocalScript" for child in tree["children"]))
        self.assertTrue(any(child.get("attributes", {}).get("DesignerRasterized") for child in tree["children"]))
        custom_source = ui_designer.generate_logic_source(document, "StarterGui.Group")
        self.assertIn('player:WaitForChild("PlayerGui"):WaitForChild("Group"):WaitForChild("DesignerGui")', custom_source)
        custom_tree, _ = ui_designer.build_screen_gui(document, "StarterGui.Group")
        custom_script = next(child for child in custom_tree["children"] if child["name"] == "DesignerLogic")
        self.assertEqual(custom_script["source"], custom_source)
        with self.assertRaises(ValueError):
            ui_designer.generate_logic_source(document, "StarterGui..Invalid")
        raster_button = next(child for child in tree["children"] if child["name"] == "ActionButton")
        self.assertEqual(raster_button["className"], "ImageButton")
        self.assertNotIn("Text", raster_button["properties"])
        self.assertTrue(any(child["name"] == "LabelText" for child in raster_button["children"]))

    def test_no_peer_and_action_authorization_are_explicit(self):
        document = ui_designer.layout_from_prompt("A simple HUD screen")
        result = ui_designer.send_to_studio(FakeStudio(False), {"document": document})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_peer")
        self.assertFalse(result["installedInStudio"])
        self.assertTrue(is_tool_call_read_only("ui_designer", {"action": "preview", "document": document}))
        self.assertTrue(is_tool_call_read_only("ui_designer", {"action": "export", "document": document}))
        self.assertFalse(is_tool_call_read_only("ui_designer", {"action": "save", "document": document}))
        self.assertFalse(is_tool_call_read_only("ui_designer", {"action": "send", "document": document}))
        self.assertFalse(is_tool_call_read_only("ui_designer", {"action": {"bad": "type"}}))
        with self.assertRaises(ValueError):
            ui_designer.handle_request(None, [])
        with self.assertRaises(ValueError):
            ui_designer.handle_request(None, {"action": "preview", "document": document, "includeRaster": "false"})
        studio = FakeStudio()
        with self.assertRaises(ValueError):
            ui_designer.send_to_studio(studio, {"document": document, "publishVia": "everywhere"})
        self.assertEqual(studio.jobs, [])

    def test_invalid_logic_target_and_arbitrary_source_are_refused(self):
        document = ui_designer.layout_from_prompt("A shop screen")
        document["layers"][0]["logic"] = [{
            "id": "bad_block", "trigger": "button_pressed", "source": "action",
            "actions": [{"action": "toggle", "target": "does_not_exist"}],
        }]
        with self.assertRaises(ValueError):
            ui_designer.generate_logic_source(document)
        hostile = dict(document)
        hostile["source"] = "loadstring('return 1')"
        with self.assertRaises(ValueError):
            ui_designer.normalize_document(hostile)

        document["layers"][0]["logic"] = []
        action = next(layer for layer in document["layers"] if layer["id"] == "action")
        action["logic"][0]["id"] = "bad-block"
        source = ui_designer.generate_logic_source(document)
        self.assertIn("local button_0", source)
        self.assertNotIn("button_bad-block", source)
        self.assertTrue(check_luau_source(source, "DesignerLogic.lua")["ok"])

    def test_raster_effects_and_source_images_are_not_dropped(self):
        document = ui_designer.layout_from_prompt("A shop screen")
        layer = next(item for item in document["layers"] if item["id"] == "card")
        plain = dict(layer)
        plain["effects"] = []
        glowing = dict(layer)
        glowing["effects"] = [{"type": "glow", "value": 12}]
        plain_png = ui_designer.rasterize_layer(document, plain)
        glowing_png = ui_designer.rasterize_layer(document, glowing)
        self.assertNotEqual(plain_png["sha256"], glowing_png["sha256"])

        image_layer = dict(layer)
        image_layer.update({
            "id": "source_image", "name": "SourceImageLayer", "type": "ImageLabel",
            "image": "rbxassetid://123456", "effects": [{"type": "glow", "value": 8}],
        })
        document["layers"].append(image_layer)
        tree, raster_items = ui_designer.build_screen_gui(document)
        node = next(child for child in tree["children"] if child["name"] == "SourceImageLayer")
        self.assertEqual(node["className"], "ImageLabel")
        source = next(child for child in node["children"] if child["name"] == "SourceImage")
        self.assertEqual(source["properties"]["Image"], "rbxassetid://123456")
        self.assertTrue(any(item["layerId"] == "source_image" for item in raster_items))

    def test_developer_timer_persists_explicit_sessions(self):
        self.assertFalse(developer_time.handle_request({"action": "status"})["running"])
        developer_time.handle_request({"action": "start"})
        stopped = developer_time.handle_request({"action": "stop", "note": "Designer test"})
        self.assertFalse(stopped["running"])
        self.assertEqual(stopped["sessionCount"], 1)
        self.assertEqual(stopped["sessions"][0]["note"], "Designer test")
        self.assertEqual(developer_time.handle_request({"action": "reset"})["elapsedSeconds"], 0)


if __name__ == "__main__":
    unittest.main()
