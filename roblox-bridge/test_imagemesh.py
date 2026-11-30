#!/usr/bin/env python3
"""Tests for `imagemesh.py` and the `image_to_mesh` tool.

What is actually being defended here:

  * the silhouette really is measured: the mask is trimmed, symmetrised and
    downsampled to the requested cell budget, and an empty or full-frame mask is
    an error rather than a silent blob;
  * every reconstruction is a *solid* - closed, consistently wound, positive
    volume, resting on y=0 with the requested height - because an inside-out or
    open mesh renders black and breaks collision;
  * the same image always produces the same mesh (hash equality), so a result
    quoted in a bug report can be reproduced;
  * the rig is honest: a humanoid gets 18 bones and every vertex has at most
    three normalised influences drawn from the bone it is closest to plus that
    bone's parent and children; a wide silhouette does not get a fake skeleton;
  * the generated Luau compiles with zero undefined globals and uses the
    documented EditableMesh call order (SetVertexBones before
    SetVertexBoneWeights) before a single line is sent to Studio;
  * `image_to_mesh` in file mode needs no peer, writes every artifact it claims
    and says plainly that texturing was not applied.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import image_pipeline  # noqa: E402
import imagemesh  # noqa: E402
import mcp_core  # noqa: E402
import meshgen  # noqa: E402
from image_to_mesh_tool import image_to_mesh_helper  # noqa: E402

BONE_NAMES = ("Root", "Hips", "Spine", "Chest", "Neck", "Head",
              "LeftShoulder", "LeftElbow", "LeftWrist",
              "RightShoulder", "RightElbow", "RightWrist",
              "LeftHip", "LeftKnee", "LeftAnkle",
              "RightHip", "RightKnee", "RightAnkle")


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #

def figure_rgba(width=96, height=192):
    """An upright figure: head, torso, two arms, two legs, opaque background."""
    rgba = bytearray(width * height * 4)

    def fill(x0, y0, x1, y1, colour):
        for y in range(max(0, y0), min(height, y1)):
            for x in range(max(0, x0), min(width, x1)):
                i = (y * width + x) * 4
                rgba[i:i + 4] = bytes((colour[0], colour[1], colour[2], 255))

    fill(36, 6, 60, 32, (210, 180, 150))
    fill(30, 34, 66, 110, (60, 90, 160))
    fill(18, 36, 30, 104, (60, 90, 160))
    fill(66, 36, 78, 104, (60, 90, 160))
    fill(34, 112, 47, 186, (40, 50, 90))
    fill(49, 112, 62, 186, (40, 50, 90))
    for i in range(3, len(rgba), 4):  # opaque background: no alpha channel to key on
        rgba[i] = 255
    return width, height, bytes(rgba)


def blob_rgba(width=120, height=110):
    """A wide, short, solid rectangle: a prop, not a body."""
    rgba = bytearray(width * height * 4)
    for y in range(20, 90):
        for x in range(15, 105):
            i = (y * width + x) * 4
            rgba[i:i + 4] = bytes((140, 90, 60, 255))
    return width, height, bytes(rgba)


def circle_rgba(width=128, height=120):
    """A transparent-background disc: exercises the alpha mask."""
    rgba = bytearray(width * height * 4)
    cx, cy, r = width / 2.0, height / 2.0, 44
    for y in range(height):
        for x in range(width):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                i = (y * width + x) * 4
                rgba[i:i + 4] = bytes((240, 200, 60, 255))
    return width, height, bytes(rgba)


def png_bytes(width, height, rgba):
    return image_pipeline.encode_png_rgba(width, height, rgba)


_ANALYSIS = {}
_SHAPES = {}
_RIGS = {}


def setUpModule():
    w, h, data = figure_rgba()
    _ANALYSIS["figure"] = imagemesh.analyse(data, w, h, max_cells=36)
    for shape in imagemesh.SHAPES:
        if shape == "auto":
            continue
        _SHAPES[shape] = imagemesh.build_shape(_ANALYSIS["figure"], shape, height=6.0)
    groups, _ = _SHAPES["limbs"]
    _RIGS["humanoid"], _ = imagemesh.build_rig(_ANALYSIS["figure"], groups, rig="auto")
    _RIGS["static"], _ = imagemesh.build_rig(_ANALYSIS["figure"], groups, rig="static")
    bw, bh, bdata = blob_rgba()
    _ANALYSIS["blob"] = imagemesh.analyse(bdata, bw, bh, max_cells=32)


# --------------------------------------------------------------------------- #
# mask and analysis
# --------------------------------------------------------------------------- #

class TestAnalysis(unittest.TestCase):
    def test_mask_is_trimmed_and_symmetrised(self):
        analysis = _ANALYSIS["figure"]
        box = analysis["mask"]["box"]
        self.assertEqual(box[0], 18)  # left edge of the arm
        self.assertEqual(box[2], 78)  # right edge of the arm
        self.assertEqual(analysis["mask"]["mode"], "background")  # the fixture has no alpha
        self.assertEqual(analysis["mask"]["requested"], "auto")
        self.assertTrue(analysis["symmetrised"])
        self.assertGreaterEqual(analysis["symmetry"], 0.9)

    def test_grid_respects_the_cell_budget(self):
        analysis = _ANALYSIS["figure"]
        self.assertLessEqual(analysis["_cells"], 36)
        self.assertLessEqual(analysis["_rows"], 36)
        self.assertTrue(analysis["grid"]["fill"] > 0.1)

    def test_aspect_and_colour_are_measured(self):
        analysis = _ANALYSIS["figure"]
        self.assertGreater(analysis["aspect"], 2.5)
        average = analysis["colour"]["average"]
        self.assertTrue(60 <= average[0] <= 90, average)
        self.assertTrue(70 <= average[1] <= 110, average)
        self.assertTrue(120 <= average[2] <= 170, average)
        self.assertTrue(1 <= len(analysis["colour"]["palette"]) <= 8)

    def test_auto_mask_prefers_alpha_when_the_image_has_transparency(self):
        w, h, data = circle_rgba()
        auto = imagemesh.analyse(data, w, h, max_cells=24)
        self.assertEqual(auto["mask"]["mode"], "alpha")
        self.assertEqual(auto["mask"]["requested"], "auto")
        self.assertGreater(auto["mask"]["pixels"], 5000)
        explicit = imagemesh.analyse(data, w, h, max_cells=24, mask="alpha")
        self.assertEqual(explicit["mask"]["pixels"], auto["mask"]["pixels"])
        self.assertGreater(auto["mask"]["pixels"], 5000)

    def test_luma_mask_keeps_the_bright_subject(self):
        w, h, data = figure_rgba()
        bright = imagemesh.analyse(data, w, h, max_cells=24, mask="luma", threshold=0.66)
        dark = imagemesh.analyse(data, w, h, max_cells=24, mask="luma", threshold=0.3)
        self.assertLess(bright["mask"]["pixels"], dark["mask"]["pixels"])
        self.assertGreater(bright["mask"]["pixels"], 0)

    def test_empty_and_full_masks_are_refused_with_a_reason(self):
        w, h, data = figure_rgba()
        empty = bytearray(data)
        for i in range(3, len(empty), 4):
            empty[i] = 0
        with self.assertRaises(ValueError) as caught:
            imagemesh.analyse(bytes(empty), w, h, mask="alpha")
        self.assertIn("mask is empty", str(caught.exception))
        full = bytearray(w * h * 4)
        for i in range(0, len(full), 4):
            full[i:i + 4] = bytes((255, 255, 255, 255))
        with self.assertRaises(ValueError) as caught:
            imagemesh.analyse(bytes(full), w, h, mask="alpha")
        self.assertIn("entire image", str(caught.exception))

    def test_bad_analysis_arguments_are_refused(self):
        w, h, data = figure_rgba()
        with self.assertRaises(ValueError):
            imagemesh.analyse(data, w, h, mask="magic")
        with self.assertRaises(ValueError):
            imagemesh.analyse(data, w, h, threshold=1.5)
        with self.assertRaises(ValueError):
            imagemesh.analyse(data, w, h, max_cells=2)

    def test_analysis_is_deterministic_and_the_mask_png_round_trips(self):
        w, h, data = figure_rgba()
        first = imagemesh.analyse(data, w, h, max_cells=30)
        second = imagemesh.analyse(data, w, h, max_cells=30)
        self.assertEqual(imagemesh.public_analysis(first), imagemesh.public_analysis(second))
        width, height, rgba = image_pipeline.decode_any_to_rgba(imagemesh.mask_png(first), "mask.png")
        self.assertEqual(width % first["_cells"], 0)
        self.assertEqual(height % first["_rows"], 0)
        self.assertEqual(rgba[3], 0)  # the trimmed corner is background

    def test_decode_reports_oversized_images(self):
        w, h = 4000, 1001  # 4.004 MP, over MAX_PIXELS
        rgba = bytes(w * h * 4)
        with self.assertRaises(ValueError):
            imagemesh.decode_image_bytes(png_bytes(w, h, rgba), "big.png")


# --------------------------------------------------------------------------- #
# geometry
# --------------------------------------------------------------------------- #

class TestShapes(unittest.TestCase):
    def test_every_shape_is_a_closed_positive_solid(self):
        for shape, (groups, name) in _SHAPES.items():
            with self.subTest(shape=shape):
                self.assertEqual(len(groups), 1)
                group = groups[0]
                self.assertEqual(len(group["normals"]), len(group["faces"]))
                mesh = meshgen.Mesh(group["points"], group["faces"])
                self.assertTrue(mesh.is_closed(), shape)
                self.assertTrue(mesh.is_consistently_wound(), shape)
                self.assertGreater(mesh.signed_volume(), 0.0, shape)
                self.assertTrue(name)

    def test_height_is_the_longest_dimension_and_the_mesh_rests_on_zero(self):
        for shape, (groups, _) in _SHAPES.items():
            with self.subTest(shape=shape):
                stats = meshgen.group_stats(groups)
                self.assertAlmostEqual(stats["extents"][1], 6.0, places=3)
                ys = [p[1] for p in groups[0]["points"]]
                self.assertAlmostEqual(min(ys), 0.0, places=3)
                self.assertLessEqual(max(stats["extents"]), 6.0 + 1e-6)

    def test_shapes_are_under_the_studio_caps(self):
        for shape, (groups, _) in _SHAPES.items():
            with self.subTest(shape=shape):
                self.assertLessEqual(len(groups[0]["points"]), meshgen.MAX_VERTICES)
                self.assertLessEqual(len(groups[0]["faces"]), meshgen.MAX_TRIANGLES)

    def test_auto_picks_limbs_for_a_figure_and_not_for_a_prop(self):
        figure_groups, figure_name = imagemesh.build_shape(_ANALYSIS["figure"], "auto")
        self.assertEqual(figure_name, "Limbs")
        blob_groups, blob_name = imagemesh.build_shape(_ANALYSIS["blob"], "auto")
        self.assertNotEqual(blob_name, "Limbs")
        self.assertTrue(blob_groups and blob_name)

    def test_limbs_keeps_the_figure_wider_than_deep_and_tapered(self):
        groups, _ = _SHAPES["limbs"]
        stats = meshgen.group_stats(groups)
        self.assertLess(stats["extents"][2], stats["extents"][0])

    def test_bad_shape_arguments_are_refused(self):
        analysis = _ANALYSIS["figure"]
        for kwargs in ({"shape": "magic"}, {"detail": "ultra"}, {"height": 0.2},
                       {"height": 100.0}, {"depth": 5.0}):
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    imagemesh.build_shape(analysis, **kwargs)

    def test_geometry_hash_is_stable_and_sensitive_to_the_grid(self):
        w, h, data = figure_rgba()
        coarse = imagemesh.analyse(data, w, h, max_cells=28)
        fine = imagemesh.analyse(data, w, h, max_cells=48)
        a, _ = imagemesh.build_shape(coarse, "loft")
        b, _ = imagemesh.build_shape(coarse, "loft")
        c, _ = imagemesh.build_shape(fine, "loft")
        self.assertEqual(meshgen.geometry_hash(a), meshgen.geometry_hash(b))
        self.assertNotEqual(meshgen.geometry_hash(a), meshgen.geometry_hash(c))


# --------------------------------------------------------------------------- #
# rig
# --------------------------------------------------------------------------- #

class TestRig(unittest.TestCase):
    def test_humanoid_classification_and_bone_names(self):
        rig = _RIGS["humanoid"]
        self.assertEqual(rig["rig"], "humanoid")
        self.assertTrue(rig["skinned"])
        self.assertEqual([b["name"] for b in rig["bones"]], list(BONE_NAMES))
        self.assertEqual(rig["stats"]["bones"], 18)
        self.assertIn("aspect", rig["classification"]["reason"])

    def test_parents_come_before_children(self):
        for index, bone in enumerate(_RIGS["humanoid"]["bones"]):
            if bone["parent"] is None:
                self.assertEqual(index, 0)
            else:
                self.assertLess(bone["parent"], index)

    def test_every_vertex_has_at_most_three_normalised_influences(self):
        rig = _RIGS["humanoid"]
        points = len(_SHAPES["limbs"][0][0]["points"])
        weights = rig["weights"]
        self.assertEqual(len(weights), points)
        top = {}
        for vertex, pairs in enumerate(weights):
            self.assertTrue(pairs, f"vertex {vertex} is unweighted")
            self.assertLessEqual(len(pairs), 3)
            self.assertAlmostEqual(sum(p[1] for p in pairs), 1.0, places=3)
            for index, weight in pairs:
                self.assertTrue(0 <= index < len(rig["bones"]))
                self.assertGreaterEqual(weight, 0.0)
            top[vertex] = max(pairs, key=lambda p: p[1])[0]
        self.assertTrue(top)

    def test_influences_are_the_nearest_bone_or_an_adjacent_one(self):
        rig = _RIGS["humanoid"]
        bones = rig["bones"]
        points = _SHAPES["limbs"][0][0]["points"]
        children = {i: [] for i in range(len(bones))}
        for index, bone in enumerate(bones):
            if bone["parent"] is not None:
                children[bone["parent"]].append(index)

        def nearest(point):
            best, best_distance = 0, float("inf")
            for index, bone in enumerate(bones):
                distance = imagemesh._segment_distance(point, bone["head"], bone["tail"])
                if distance < best_distance:
                    best, best_distance = index, distance
            return best

        for vertex, pairs in enumerate(rig["weights"]):
            index = nearest(points[vertex])
            allowed = {index, bones[index]["parent"]}
            allowed.update(children[index])
            allowed.discard(None)
            for influence, _ in pairs:
                self.assertIn(influence, allowed)

    def test_a_wide_silhouette_gets_no_fake_skeleton(self):
        groups, _ = imagemesh.build_shape(_ANALYSIS["blob"], "inflate")
        rig, _ = imagemesh.build_rig(_ANALYSIS["blob"], groups, rig="auto")
        self.assertEqual(rig["rig"], "static")
        self.assertFalse(rig["skinned"])
        self.assertEqual(rig["bones"], [])
        self.assertEqual(rig["weights"], [])

    def test_a_static_build_can_be_forced_to_skin(self):
        groups, _ = imagemesh.build_shape(_ANALYSIS["blob"], "inflate")
        rig, _ = imagemesh.build_rig(_ANALYSIS["blob"], groups, rig="humanoid")
        self.assertEqual(rig["rig"], "humanoid")
        self.assertEqual(len(rig["bones"]), 18)

    def test_bad_rig_mode_is_refused(self):
        groups, _ = _SHAPES["limbs"]
        with self.assertRaises(ValueError):
            imagemesh.build_rig(_ANALYSIS["figure"], groups, rig="ragdoll")


# --------------------------------------------------------------------------- #
# Luau
# --------------------------------------------------------------------------- #

class TestLuau(unittest.TestCase):
    def _check(self, code, label):
        check = mcp_core.check_luau_source(code, f"{label}.lua")
        self.assertTrue(check.get("toolchainAvailable"), "bundled Luau toolchain missing")
        self.assertTrue(check["syntaxOk"], check.get("compileErrors"))
        self.assertEqual(check["undefinedGlobals"], [], label)
        self.assertEqual(check["unusedVariables"], [], label)

    def test_skinned_builder_compiles_and_uses_the_documented_call_order(self):
        groups, _ = _SHAPES["limbs"]
        code = imagemesh.build_luau(groups, _RIGS["humanoid"], model_name="Hero")
        self._check(code, "hero")
        for token in ("mesh:AddBone", "mesh:SetVertexBones", "mesh:SetVertexBoneWeights",
                      "CreateMeshPartAsync", "Content.fromObject", "AnimationController",
                      "Instance.new(\"Bone\")", '"created_skinned"'):
            self.assertIn(token, code, token)
        self.assertLess(code.index("mesh:SetVertexBones"), code.index("mesh:SetVertexBoneWeights"))

    def test_static_builder_compiles_and_never_calls_AddBone(self):
        groups, _ = imagemesh.build_shape(_ANALYSIS["blob"], "inflate")
        rig, _ = imagemesh.build_rig(_ANALYSIS["blob"], groups, rig="static")
        code = imagemesh.build_luau(groups, rig, model_name="Prop")
        self._check(code, "prop")
        self.assertNotIn("mesh:AddBone", code)
        self.assertNotIn("SetVertexBones", code)
        self.assertIn('local skinStatus = "not_requested"', code)

    def test_bone_cframes_are_in_mesh_local_space(self):
        groups, _ = _SHAPES["limbs"]
        code = imagemesh.build_luau(groups, _RIGS["humanoid"], model_name="Hero")
        head = _RIGS["humanoid"]["bones"][5]  # Head
        literal = "head=Vector3.new(%s, %s, %s)" % tuple(imagemesh._fmt(v) for v in head["head"])
        self.assertIn(literal, code)
        self.assertIn("CFrame = CFrame.new(spec.head)", code)

    def test_builder_quotes_the_model_name(self):
        groups, _ = _SHAPES["limbs"]
        code = imagemesh.build_luau(groups, _RIGS["humanoid"],
                                    model_name='Evil" .. (function() end)() .. "')
        self.assertIn('\\" .. (function() end)() ..', code)
        self._check(code, "evil")

    def test_builder_refuses_unknown_fidelities(self):
        groups, _ = _SHAPES["limbs"]
        with self.assertRaises(ValueError):
            imagemesh.build_luau(groups, _RIGS["humanoid"], collision_fidelity="Magic")
        with self.assertRaises(ValueError):
            imagemesh.build_luau(groups, _RIGS["humanoid"], render_fidelity="Magic")


# --------------------------------------------------------------------------- #
# manifest
# --------------------------------------------------------------------------- #

class TestManifest(unittest.TestCase):
    def test_manifest_records_the_deferred_texture_stage(self):
        groups, _ = _SHAPES["limbs"]
        manifest = imagemesh.manifest(_ANALYSIS["figure"], groups, _RIGS["humanoid"], "Hero")
        self.assertEqual(manifest["schema"], imagemesh.SCHEMA)
        self.assertEqual(manifest["texturing"]["state"], "deferred")
        self.assertTrue(manifest["texturing"]["palette"])
        self.assertEqual(len(manifest["rig"]["bones"]), 18)
        self.assertNotIn("weights", manifest["rig"])
        self.assertEqual(manifest["mesh"]["color"], groups[0]["color"])

    def test_pipeline_hash_is_stable_and_rig_sensitive(self):
        groups, _ = _SHAPES["limbs"]
        first = imagemesh.pipeline_hash(_ANALYSIS["figure"], groups, _RIGS["humanoid"])
        again = imagemesh.pipeline_hash(_ANALYSIS["figure"], groups, _RIGS["humanoid"])
        static = imagemesh.pipeline_hash(_ANALYSIS["figure"], groups, _RIGS["static"])
        self.assertEqual(first, again)
        self.assertNotEqual(first, static)


# --------------------------------------------------------------------------- #
# tool wiring
# --------------------------------------------------------------------------- #

class _StubClient:
    read_only = False

    def __init__(self, status="created_skinned"):
        self.status = status
        self.calls = []

    def submit_job(self, kind, payload, **kwargs):
        self.calls.append({"kind": kind, "payload": payload, "kwargs": kwargs})
        value = {"status": self.status, "skin": "skinned", "bones": 18,
                 "modelPath": "Workspace.ArenaMeshes.Hero",
                 "meshPart": "Workspace.ArenaMeshes.Hero.Hero_Mesh"}
        return {"id": "job-1", "status": "done",
                "result": {"returned": json.dumps(value), "value": value, "dm": "edit"}}


class TestToolWiring(unittest.TestCase):
    def test_tool_is_registered_with_the_expected_enums(self):
        spec = mcp_core.TOOL_MAP.get("image_to_mesh")
        self.assertIsNotNone(spec)
        props = spec["inputSchema"]["properties"]
        self.assertEqual(props["shape"]["enum"], list(imagemesh.SHAPES))
        self.assertEqual(props["rig"]["enum"], list(imagemesh.RIGS))
        self.assertEqual(props["mask"]["enum"], list(imagemesh.MASKS))
        self.assertTrue(spec["annotations"]["idempotentHint"])

    def test_file_mode_is_read_only_and_studio_mode_is_not(self):
        self.assertTrue(mcp_core.is_tool_call_read_only("image_to_mesh", {"mode": "file"}))
        self.assertFalse(mcp_core.is_tool_call_read_only("image_to_mesh", {}))
        self.assertFalse(mcp_core.is_tool_call_read_only("image_to_mesh", {"mode": "studio"}))
        self.assertIn("image_to_mesh", mcp_core.INSPECTOR_MIXED_TOOLS)

    def test_registry_entry_stays_unique(self):
        names = [t["name"] for t in mcp_core.TOOL_SPECS]
        self.assertEqual(names.count("image_to_mesh"), 1)
        self.assertEqual(len(names), len(set(names)))

    def test_file_mode_writes_every_artifact_and_needs_no_peer(self):
        w, h, data = figure_rgba()
        payload = "data:image/png;base64," + base64.b64encode(png_bytes(w, h, data)).decode()
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("BRIDGE_STATE_DIR")
            os.environ["BRIDGE_STATE_DIR"] = tmp
            try:
                result = image_to_mesh_helper(None, {
                    "base64Data": payload, "mode": "file", "name": "TestFig", "maxCells": 28})
            finally:
                if old is None:
                    os.environ.pop("BRIDGE_STATE_DIR", None)
                else:
                    os.environ["BRIDGE_STATE_DIR"] = old
            for key in ("obj", "mtl", "mask", "preview", "metadata"):
                self.assertTrue(Path(result["files"][key]).is_file(), key)
            obj = Path(result["files"]["obj"]).read_bytes()
            self.assertEqual(hashlib.sha256(obj).hexdigest(), result["files"]["objSha256"])
            for key in ("mask", "preview"):
                self.assertEqual(Path(result["files"][key]).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            meta = json.loads(Path(result["files"]["metadata"]).read_text())
            self.assertEqual(meta["mesh"]["geometryHash"], result["mesh"]["geometryHash"])
            self.assertEqual(meta["texturing"]["state"], "deferred")
            self.assertEqual(result["studio"]["status"], "skipped")
            self.assertEqual(result["mode"]["effective"], "file")
            self.assertFalse(result["texturing"]["applied"])
            self.assertEqual(result["rig"]["rig"], "humanoid")
            self.assertTrue(result["_mcp_image_png_b64"])

    def test_every_image_source_is_accepted(self):
        w, h, data = figure_rgba()
        encoded = png_bytes(w, h, data)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "figure.png"
            src.write_bytes(encoded)
            old = os.environ.get("BRIDGE_STATE_DIR")
            os.environ["BRIDGE_STATE_DIR"] = tmp
            try:
                for args in ({"filePath": str(src)},
                             {"base64Data": base64.b64encode(encoded).decode()},
                             {"proceduralPreset": "icon_sword"}):
                    with self.subTest(source=list(args)[0]):
                        result = image_to_mesh_helper(None, dict(args, mode="file",
                                                                 saveFiles=False, preview=False))
                        self.assertTrue(result["ok"])
                        self.assertEqual(result["files"], {})
            finally:
                if old is None:
                    os.environ.pop("BRIDGE_STATE_DIR", None)
                else:
                    os.environ["BRIDGE_STATE_DIR"] = old

    def test_missing_source_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            image_to_mesh_helper(None, {"mode": "file"})
        self.assertIn("Provide one image source", str(caught.exception))

    def test_bad_arguments_are_refused_before_any_work(self):
        for args in ({"base64Data": "AAAA", "shape": "magic"},
                     {"base64Data": "AAAA", "rig": "ragdoll"},
                     {"base64Data": "AAAA", "mask": "magic"},
                     {"base64Data": "AAAA", "maxCells": 400},
                     {"base64Data": "AAAA", "height": 0.1},
                     {"base64Data": "AAAA", "smooth": 9}):
            with self.subTest(**args):
                with self.assertRaises(ValueError):
                    image_to_mesh_helper(None, dict(args, mode="file"))

    def test_studio_mode_without_a_peer_is_an_error_not_a_silent_file(self):
        w, h, data = figure_rgba()
        payload = base64.b64encode(png_bytes(w, h, data)).decode()
        with self.assertRaises(ValueError) as caught:
            image_to_mesh_helper(None, {"base64Data": payload, "mode": "studio",
                                        "saveFiles": False, "preview": False})
        self.assertIn("Studio peer", str(caught.exception))

    def test_studio_mode_runs_one_execute_luau_job_and_reports_created_skinned(self):
        w, h, data = figure_rgba()
        payload = base64.b64encode(png_bytes(w, h, data)).decode()
        client = _StubClient()
        result = image_to_mesh_helper(client, {
            "base64Data": payload, "mode": "studio", "saveFiles": False, "preview": False})
        self.assertEqual(result["studio"]["status"], "created_skinned")
        jobs = [c for c in client.calls if c["kind"] == "run_luau"]
        self.assertEqual(len(jobs), 1)
        code = jobs[0]["payload"]["code"]
        self.assertIn("mesh:AddBone", code)
        self.assertIn("SetVertexBoneWeights", code)
        self.assertEqual(result["luau"]["undefinedGlobals"], [])
        self.assertTrue(result["luau"]["syntaxOk"])

    def test_a_stub_that_returns_no_status_is_reported_as_unverified(self):
        class _Blank(_StubClient):
            def submit_job(self, kind, payload, **kwargs):
                self.calls.append({"kind": kind, "payload": payload, "kwargs": kwargs})
                return {"id": "job-9", "status": "done", "result": {"returned": "ok"}}

        w, h, data = circle_rgba()
        payload = base64.b64encode(png_bytes(w, h, data)).decode()
        result = image_to_mesh_helper(_Blank(), {
            "base64Data": payload, "mode": "studio", "saveFiles": False, "preview": False})
        self.assertEqual(result["studio"]["status"], "unverified_response")
        self.assertTrue(any("unverified" in w.lower() for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
