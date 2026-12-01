#!/usr/bin/env python3
"""Tests for `meshgen.py` and the `generate_mesh` tool.

What is actually being defended here:

  * the geometry is a *solid*: every group is closed, consistently wound and has
    positive signed volume, because an inside-out mesh renders black and takes
    collision with it;
  * the same inputs hash the same, so a mesh quoted by `geometryHash` can be
    reproduced by anyone;
  * the OBJ/MTL an operator may import agree with the counts the tool reports;
  * the generated Luau compiles and has no undefined globals before it is ever
    sent to Studio (a syntax error there would be a failed job, not a mesh);
  * the tool tells the truth about which sink ran: created / unavailable /
    unverified / files-only are different results.

Offline throughout: the Luau compiler and analyzer are bundled under `tools/`,
and the "Studio" here is a stub that returns envelopes.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import mcp_core  # noqa: E402
import meshgen  # noqa: E402


# --------------------------------------------------------------------------- #
# geometry
# --------------------------------------------------------------------------- #

class TestGeometry(unittest.TestCase):
    def test_every_kind_builds_a_closed_positive_solid(self):
        for kind in meshgen.KINDS:
            for detail in ("low", "medium"):
                with self.subTest(kind=kind, detail=detail):
                    groups = meshgen.build(kind, seed=11, detail=detail)
                    self.assertGreaterEqual(len(groups), 1)
                    for group in groups:
                        mesh = meshgen.Mesh(group["points"], group["faces"])
                        self.assertTrue(mesh.is_closed(), f"{kind}/{group['name']} is not closed")
                        self.assertTrue(mesh.is_consistently_wound(),
                                        f"{kind}/{group['name']} has inconsistent winding")
                        self.assertGreater(mesh.signed_volume(), 0.0)
                        self.assertTrue(mesh.validate())

    def test_every_group_has_one_normal_per_face(self):
        for kind in meshgen.KINDS:
            with self.subTest(kind=kind):
                for group in meshgen.build(kind, seed=2):
                    self.assertEqual(len(group["normals"]), len(group["faces"]))
                    for normal in group["normals"]:
                        self.assertAlmostEqual(sum(c * c for c in normal), 1.0, places=4)

    def test_same_seed_is_the_same_mesh_and_a_new_seed_is_not(self):
        first = meshgen.geometry_hash(meshgen.build("rock", seed=5))
        again = meshgen.geometry_hash(meshgen.build("rock", seed=5))
        other = meshgen.geometry_hash(meshgen.build("rock", seed=6))
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)

    def test_size_is_the_longest_dimension_and_the_prop_rests_on_y_zero(self):
        for kind in ("rock", "tree", "arch", "coin"):
            with self.subTest(kind=kind):
                groups = meshgen.build(kind, seed=3, size=6.0)
                stats = meshgen.group_stats(groups)
                self.assertAlmostEqual(max(stats["extents"]), 6.0, delta=0.02)
                ys = [p[1] for g in groups for p in g["points"]]
                self.assertAlmostEqual(min(ys), 0.0, delta=0.002)
                xs = [p[0] for g in groups for p in g["points"]]
                zs = [p[2] for g in groups for p in g["points"]]
                self.assertAlmostEqual((min(xs) + max(xs)) / 2.0, 0.0, delta=0.02)
                self.assertAlmostEqual((min(zs) + max(zs)) / 2.0, 0.0, delta=0.02)

    def test_detail_changes_density_and_stays_under_the_caps(self):
        low = meshgen.group_stats(meshgen.build("rock", seed=1, detail="low"))
        high = meshgen.group_stats(meshgen.build("rock", seed=1, detail="high"))
        self.assertLess(low["triangles"], high["triangles"])
        self.assertLessEqual(high["vertices"], meshgen.MAX_VERTICES)
        self.assertLessEqual(high["triangles"], meshgen.MAX_TRIANGLES)

    def test_material_and_colour_overrides_apply_only_to_single_group_kinds(self):
        rock = meshgen.build("rock", seed=1, material="Granite", color=[10, 20, 30])[0]
        self.assertEqual(rock["material"], "Granite")
        self.assertEqual(rock["color"], [10, 20, 30])
        tree = meshgen.build("tree", seed=1, material="Granite", color=[10, 20, 30])
        self.assertEqual([g["material"] for g in tree], ["Wood", "LeafyGrass"])

    def test_bad_arguments_are_refused_with_a_readable_message(self):
        with self.assertRaisesRegex(ValueError, "unknown mesh kind"):
            meshgen.build("dragon", seed=1)
        with self.assertRaisesRegex(ValueError, "unknown detail"):
            meshgen.build("rock", detail="ultra")
        with self.assertRaisesRegex(ValueError, "size must be"):
            meshgen.build("rock", size=0.1)

    def test_orientation_repair_fixes_an_inverted_component(self):
        mesh = meshgen.orient_consistently(meshgen.box((2.0, 2.0, 2.0)))
        mesh.faces = [(a, c, b) for a, b, c in mesh.faces]
        self.assertLess(mesh.signed_volume(), 0.0)
        fixed = meshgen.orient_consistently(mesh)
        self.assertGreater(fixed.signed_volume(), 0.0)
        self.assertTrue(fixed.is_consistently_wound())

    def test_orientation_repair_handles_several_components(self):
        mesh = meshgen.box((1.0, 1.0, 1.0))
        other = meshgen.box((1.0, 1.0, 1.0), origin=(4.0, 0.0, 0.0))
        other.faces = [(a, c, b) for a, b, c in other.faces]
        mesh.merge(other)
        fixed = meshgen.orient_consistently(mesh)
        self.assertTrue(fixed.is_consistently_wound())
        self.assertGreater(fixed.signed_volume(), 0.0)

    def test_validate_rejects_broken_topology(self):
        mesh = meshgen.box()
        mesh.faces.append((0, 0, 1))
        with self.assertRaises(ValueError):
            mesh.validate()
        out_of_range = meshgen.Mesh([(0, 0, 0)], [(0, 0, 5)])
        with self.assertRaisesRegex(ValueError, "out of range"):
            out_of_range.validate()


# --------------------------------------------------------------------------- #
# OBJ / MTL / preview
# --------------------------------------------------------------------------- #

class TestExports(unittest.TestCase):
    def _parse_obj(self, text):
        verts, normals, faces, groups = 0, 0, [], []
        for line in text.splitlines():
            if line.startswith("v "):
                verts += 1
            elif line.startswith("vn "):
                normals += 1
            elif line.startswith("f "):
                corners = line[2:].split()
                self.assertEqual(len(corners), 3)
                faces.append([int(c.split("//")[0]) - 1 for c in corners])
            elif line.startswith("o "):
                groups.append(line[2:])
        return verts, normals, faces, groups

    def test_obj_agrees_with_the_reported_stats(self):
        groups = meshgen.build("tree", seed=8)
        stats = meshgen.group_stats(groups)
        text = meshgen.obj_text(groups, name="tree_s8")
        verts, normals, faces, names = self._parse_obj(text)
        self.assertEqual(verts, stats["vertices"])
        self.assertEqual(normals, stats["triangles"])
        self.assertEqual(len(faces), stats["triangles"])
        self.assertEqual(len(names), len(groups))
        for face in faces:
            for index in face:
                self.assertTrue(0 <= index < verts)

    def test_obj_is_deterministic_and_mentions_the_importer(self):
        groups = meshgen.build("crate", seed=2)
        first = meshgen.obj_text(groups, name="crate")
        second = meshgen.obj_text(meshgen.build("crate", seed=2), name="crate")
        self.assertEqual(first, second)
        self.assertIn("3D Importer", first)
        self.assertIn("units: studs", first)

    def test_mtl_has_one_material_per_group(self):
        groups = meshgen.build("mushroom", seed=1)
        mtl = meshgen.mtl_text(groups)
        self.assertEqual(mtl.count("newmtl "), len(groups))
        self.assertIn("Kd ", mtl)

    def test_preview_is_a_png_with_the_requested_size(self):
        png = meshgen.render_preview_png(meshgen.build("crystal", seed=1), width=200, height=150)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = struct.unpack(">II", png[16:24])
        self.assertEqual((width, height), (200, 150))
        self.assertGreater(len(png), 1000)
        # every chunk must be well-formed and the stream must end with IEND
        pos, tags = 8, []
        while pos < len(png):
            length = struct.unpack(">I", png[pos:pos + 4])[0]
            tag = png[pos + 4:pos + 8]
            body = png[pos + 8:pos + 8 + length]
            crc = struct.unpack(">I", png[pos + 8 + length:pos + 12 + length])[0]
            self.assertEqual(crc, zlib.crc32(tag + body) & 0xFFFFFFFF)
            tags.append(tag)
            pos += 12 + length
        self.assertEqual(tags[0], b"IHDR")
        self.assertEqual(tags[-1], b"IEND")

    def test_preview_is_deterministic_and_covers_every_kind(self):
        for kind in meshgen.KINDS:
            with self.subTest(kind=kind):
                groups = meshgen.build(kind, seed=4, detail="low")
                first = meshgen.render_preview_png(groups, width=160, height=120)
                second = meshgen.render_preview_png(meshgen.build(kind, seed=4, detail="low"),
                                                    width=160, height=120)
                self.assertEqual(first, second)
                self.assertGreater(len(first), 500)


# --------------------------------------------------------------------------- #
# Studio builder source
# --------------------------------------------------------------------------- #

class TestLuauBuilder(unittest.TestCase):
    def test_builder_uses_the_documented_mesh_api(self):
        groups = meshgen.build("rock", seed=1, detail="low")
        code = meshgen.build_luau(groups, model_name="Rock_1")
        for needle in ("AssetService:CreateEditableMesh", "mesh:AddVertex", "mesh:AddTriangle",
                       "mesh:AddNormal", "mesh:SetFaceNormals", "mesh:RemoveUnused",
                       "AssetService:CreateMeshPartAsync(Content.fromObject(mesh))",
                       "Enum.Material[group.material]", "Enum.CollisionFidelity[collisionFidelity]"):
            self.assertIn(needle, code)
        # every vertex and face of the mesh reaches the builder
        self.assertIn("vertexCount=%d" % len(groups[0]["points"]), code)
        self.assertIn("faceCount=%d" % len(groups[0]["faces"]), code)

    def test_builder_has_one_entry_per_group(self):
        groups = meshgen.build("tree", seed=1)
        code = meshgen.build_luau(groups, model_name="Tree_1")
        self.assertIn('name="Trunk"', code)
        self.assertIn('name="Canopy"', code)

    def test_builder_compiles_without_undefined_globals_for_every_kind(self):
        for kind in meshgen.KINDS:
            with self.subTest(kind=kind):
                code = meshgen.build_luau(meshgen.build(kind, seed=1, detail="low"),
                                          model_name="Probe_1")
                check = mcp_core.check_luau_source(code, f"{kind}.lua")
                self.assertTrue(check.get("toolchainAvailable"), "bundled Luau toolchain missing")
                self.assertTrue(check["syntaxOk"], check.get("compileErrors"))
                self.assertEqual(check["undefinedGlobals"], [])
                self.assertEqual(check["unusedVariables"], [])

    def test_builder_quotes_names_instead_of_injecting_them(self):
        groups = meshgen.build("coin", seed=1)
        code = meshgen.build_luau(groups, model_name='Evil" .. (function() end)() .. "')
        self.assertIn('\\" .. (function() end)() ..', code)
        check = mcp_core.check_luau_source(code, "evil.lua")
        self.assertTrue(check["syntaxOk"])

    def test_builder_refuses_unknown_fidelities(self):
        groups = meshgen.build("coin", seed=1)
        with self.assertRaises(ValueError):
            meshgen.build_luau(groups, collision_fidelity="Magic")
        with self.assertRaises(ValueError):
            meshgen.build_luau(groups, render_fidelity="Magic")


# --------------------------------------------------------------------------- #
# tool wiring
# --------------------------------------------------------------------------- #

def _run_luau_envelope(value):
    return {"id": "job-1", "status": "done",
            "result": {"returned": json.dumps(value), "value": value, "dm": "edit"}}


class _StubClient:
    read_only = False

    def __init__(self, envelope=None):
        self.envelope = envelope
        self.calls = []

    def submit_job(self, kind, payload, **kwargs):
        self.calls.append({"kind": kind, "payload": payload, "kwargs": kwargs})
        if self.envelope is not None:
            return self.envelope
        return _run_luau_envelope({"status": "created", "api": {"editableMesh": True},
                                   "parts": [{"name": "Body"}],
                                   "modelPath": "Workspace.ArenaMeshes.Probe"})


class _NoPeerClient(_StubClient):
    def submit_job(self, kind, payload, **kwargs):
        self.calls.append({"kind": kind, "payload": payload, "kwargs": kwargs})
        return {"id": "job-2", "status": "error", "reason": "no_peer", "dm": "edit"}


class TestToolWiring(unittest.TestCase):
    def test_tool_is_registered_with_a_complete_kind_enum(self):
        spec = mcp_core.TOOL_MAP.get("generate_mesh")
        self.assertIsNotNone(spec)
        self.assertEqual(spec["inputSchema"]["required"], ["kind"])
        self.assertEqual(spec["inputSchema"]["properties"]["kind"]["enum"], list(meshgen.KINDS))
        self.assertTrue(spec["annotations"]["idempotentHint"])

    def test_file_mode_is_read_only_and_studio_mode_is_not(self):
        self.assertTrue(mcp_core.is_tool_call_read_only("generate_mesh", {"kind": "rock", "mode": "file"}))
        self.assertFalse(mcp_core.is_tool_call_read_only("generate_mesh", {"kind": "rock"}))
        self.assertFalse(mcp_core.is_tool_call_read_only("generate_mesh", {"kind": "rock", "mode": "studio"}))
        self.assertIn("generate_mesh", mcp_core.INSPECTOR_MIXED_TOOLS)

    def test_registry_entries_stay_unique(self):
        names = [t["name"] for t in mcp_core.TOOL_SPECS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names.count("generate_mesh"), 1)

    def test_file_mode_writes_every_artifact_and_needs_no_peer(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("BRIDGE_STATE_DIR")
            os.environ["BRIDGE_STATE_DIR"] = tmp
            try:
                result = mcp_core.generate_mesh_helper(None, {
                    "kind": "barrel", "seed": 7, "mode": "file", "width": 200, "height": 150,
                })
            finally:
                if old is None:
                    os.environ.pop("BRIDGE_STATE_DIR", None)
                else:
                    os.environ["BRIDGE_STATE_DIR"] = old
            files = result["files"]
            for key in ("obj", "mtl", "metadata", "preview"):
                self.assertTrue(Path(files[key]).is_file(), key)
            obj_bytes = Path(files["obj"]).read_bytes()
            self.assertEqual(__import__("hashlib").sha256(obj_bytes).hexdigest(), files["objSha256"])
            meta = json.loads(Path(files["metadata"]).read_text())
            self.assertEqual(meta["geometryHash"], result["geometryHash"])
            self.assertEqual(meta["stats"]["triangles"], result["stats"]["triangles"])
            self.assertEqual(result["studio"]["status"], "skipped")
            self.assertEqual(result["mode"]["effective"], "file")
            self.assertTrue(result["_mcp_image_png_b64"])

    def test_studio_mode_sends_one_execute_luau_job_after_a_local_syntax_check(self):
        client = _StubClient()
        result = mcp_core.generate_mesh_helper(client, {
            "kind": "crystal", "seed": 2, "mode": "studio", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["studio"]["status"], "created")
        self.assertEqual(result["mode"]["effective"], "studio")
        self.assertEqual(len(client.calls), 1)
        call = client.calls[0]
        self.assertEqual(call["kind"], "run_luau")
        self.assertEqual(call["kwargs"].get("dm"), "edit")
        self.assertIn("CreateEditableMesh", call["payload"]["code"])
        self.assertTrue(result["luau"]["syntaxOk"])
        self.assertEqual(result["luau"]["undefinedGlobals"], [])

    def test_unavailable_api_is_reported_not_hidden(self):
        client = _StubClient(_run_luau_envelope({"status": "editable_mesh_unavailable",
                                                 "api": {"editableMesh": False}}))
        result = mcp_core.generate_mesh_helper(client, {
            "kind": "coin", "mode": "auto", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["studio"]["status"], "editable_mesh_unavailable")
        self.assertTrue(any("3D Importer" in step for step in result["nextSteps"]))

    def test_a_response_without_a_status_is_unverified(self):
        client = _StubClient(_run_luau_envelope({"ok": True, "lines": 12}))
        result = mcp_core.generate_mesh_helper(client, {
            "kind": "coin", "mode": "auto", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["studio"]["status"], "unverified_response")
        self.assertTrue(any("unverified" in w.lower() for w in result["warnings"]))

    def test_confirmation_gate_is_reported_as_a_status_not_a_crash(self):
        class _GatedClient(_StubClient):
            def submit_job(self, kind, payload, **kwargs):
                raise mcp_core.GateError("confirm_required", "operator approval required")

        result = mcp_core.generate_mesh_helper(_GatedClient(), {
            "kind": "rock", "mode": "auto", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["studio"]["status"], "confirmation_required")
        self.assertTrue(any("confirmation" in step.lower() for step in result["nextSteps"]))
        self.assertTrue(any("confirmation gate" in w for w in result["warnings"]))

    def test_no_peer_falls_back_to_files_and_says_so(self):
        result = mcp_core.generate_mesh_helper(_NoPeerClient(), {
            "kind": "bush", "mode": "auto", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["mode"]["effective"], "file")
        self.assertTrue(result["mode"]["studioAttempted"])
        self.assertEqual(result["studio"]["status"], "no_peer_or_error")
        self.assertTrue(any("No Studio peer" in w for w in result["warnings"]))

    def test_studio_mode_without_a_peer_is_an_error_not_a_silent_downgrade(self):
        with self.assertRaisesRegex(ValueError, "needs a Studio peer"):
            mcp_core.generate_mesh_helper(None, {"kind": "rock", "mode": "studio"})

    def test_read_only_client_is_forced_to_files(self):
        client = _StubClient()
        client.read_only = True
        result = mcp_core.generate_mesh_helper(client, {
            "kind": "rock", "mode": "auto", "saveFiles": False, "preview": False,
        })
        self.assertEqual(result["mode"]["effective"], "file")
        self.assertEqual(client.calls, [])
        self.assertTrue(any("Inspector" in w for w in result["warnings"]))

    def test_bad_arguments_are_refused_before_anything_runs(self):
        cases = [
            {"kind": "unicorn"},
            {"kind": "rock", "mode": "magic"},
            {"kind": "rock", "detail": "ultra"},
            {"kind": "rock", "size": 999},
            {"kind": "rock", "position": [1, 2]},
            {"kind": "rock", "position": ["a", 2, 3]},
            {"kind": "rock", "collisionFidelity": "Magic"},
            {"kind": "rock", "parent": "Workspace; print('x')"},
        ]
        for args in cases:
            with self.subTest(args=args):
                payload = {"mode": "file", "preview": False, "saveFiles": False}
                payload.update(args)
                with self.assertRaises(ValueError):
                    mcp_core.generate_mesh_helper(None, payload)

    def test_colour_channels_are_clamped_not_rejected(self):
        result = mcp_core.generate_mesh_helper(None, {
            "kind": "rock", "color": [1, 2, 999], "mode": "file",
            "preview": False, "saveFiles": False,
        })
        self.assertEqual(result["model"]["groups"][0]["color"], [1, 2, 255])

    def test_name_is_sanitised_and_default_name_is_descriptive(self):
        result = mcp_core.generate_mesh_helper(None, {
            "kind": "fence_post", "seed": 3, "mode": "file", "preview": False, "saveFiles": False,
        })
        self.assertEqual(result["model"]["name"], "FencePost_3")
        odd = mcp_core.generate_mesh_helper(None, {
            "kind": "rock", "name": 'a/b"c;d', "mode": "file", "preview": False, "saveFiles": False,
        })
        self.assertNotIn("/", odd["model"]["name"])
        self.assertNotIn('"', odd["model"]["name"])
        self.assertNotIn(";", odd["model"]["name"])

    def test_every_kind_survives_the_full_file_pipeline(self):
        for kind in meshgen.KINDS:
            with self.subTest(kind=kind):
                result = mcp_core.generate_mesh_helper(None, {
                    "kind": kind, "seed": 1, "mode": "file", "preview": False, "saveFiles": False,
                })
                self.assertTrue(result["ok"])
                self.assertGreater(result["stats"]["triangles"], 0)

    def test_hash_is_stable_across_calls_with_the_same_arguments(self):
        args = {"kind": "stalagmite", "seed": 21, "size": 3.5, "detail": "medium",
                "mode": "file", "preview": False, "saveFiles": False}
        first = mcp_core.generate_mesh_helper(None, dict(args))
        second = mcp_core.generate_mesh_helper(None, dict(args))
        self.assertEqual(first["geometryHash"], second["geometryHash"])
        self.assertEqual(first["stats"], second["stats"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
