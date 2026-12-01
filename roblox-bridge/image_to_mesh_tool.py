"""The `image_to_mesh` tool body, kept out of mcp_core so the helper stays readable."""

from __future__ import annotations

import base64 as _b64
import hashlib
import json
import os
import re
import urllib.request
from pathlib import Path


def _load_image_bytes(args: dict) -> tuple[bytes, str, str]:
    """Resolve the five accepted image sources to (bytes, filename hint, stem)."""
    import image_pipeline
    import mcp_core

    if args.get("proceduralPreset"):
        preset = str(args["proceduralPreset"])
        width, height, rgba = image_pipeline.generate_procedural_rgba(
            preset,
            width=int(args.get("width") or 0),
            height=int(args.get("height") or 0),
            primary_hex=args.get("primaryColor"),
            secondary_hex=args.get("secondaryColor"),
        )
        return image_pipeline.encode_png_rgba(width, height, rgba), f"{preset}.png", preset

    if args.get("repoAsset"):
        images_dir = image_pipeline.find_kit_root() / "assets" / "images"
        path = mcp_core.safe_local_path(images_dir, args["repoAsset"], must_exist=True, allow_dir=False)
        return path.read_bytes(), path.name, path.stem

    if args.get("filePath"):
        path = mcp_core.safe_import_path(
            args["filePath"], suffixes=(".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tga"))
        if not path.is_file():
            raise FileNotFoundError(f"Image file not found: {path}")
        return path.read_bytes(), path.name, path.stem

    if args.get("base64Data"):
        raw = str(args["base64Data"]).strip()
        hint = "image.png"
        if raw.startswith("data:"):
            header, _, raw = raw.partition(",")
            hint = "image.jpg" if ("jpeg" in header or "jpg" in header) else "image.png"
        return _b64.b64decode(raw), hint, "image"

    if args.get("imageUrl"):
        url = mcp_core.safe_url(args["imageUrl"])
        request = urllib.request.Request(
            url, headers={"User-Agent": f"ArenaRobloxMCP/{mcp_core.MCP_SERVER_VERSION}"})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read(int(getattr(mcp_core, "MAX_DOWNLOAD_BYTES", 16 * 1024 * 1024)) + 1)
        name = Path(url.split("?", 1)[0]).name or "remote_image.png"
        return data, name, Path(name).stem or "remote_image"

    raise ValueError(
        "Provide one image source: 'filePath', 'base64Data', 'imageUrl', 'repoAsset', "
        "or 'proceduralPreset'.")


def image_to_mesh_helper(client, args: dict, peer_id: str = None) -> dict:
    """Rebuild a silhouette as a solid, rig it, and optionally build it in Studio."""
    import imagemesh
    import meshgen
    import mcp_core

    shape = str(args.get("shape") or "auto").strip().lower()
    detail = str(args.get("detail") or "medium").strip().lower()
    mask_mode = str(args.get("mask") or "auto").strip().lower()
    rig_mode = str(args.get("rig") or "auto").strip().lower()
    requested_mode = str(args.get("mode") or "auto").strip().lower()
    if shape not in imagemesh.SHAPES:
        raise ValueError(f"shape must be one of {imagemesh.SHAPES}")
    if detail not in imagemesh.DETAILS:
        raise ValueError(f"detail must be one of {imagemesh.DETAILS}")
    if mask_mode not in imagemesh.MASKS:
        raise ValueError(f"mask must be one of {imagemesh.MASKS}")
    if rig_mode not in imagemesh.RIGS:
        raise ValueError(f"rig must be one of {imagemesh.RIGS}")
    if requested_mode not in meshgen.MODES:
        raise ValueError(f"mode must be one of {meshgen.MODES}")
    try:
        height = float(args.get("height") or 6.0)
        depth = float(args.get("depth") or 0.6)
        threshold = float(args.get("threshold") or 0.5)
        tolerance = float(args.get("tolerance") or 0.12)
        max_cells = int(args.get("maxCells") or 40)
        smooth = int(args.get("smooth") or 1)
        rotation = float(args.get("rotationY") or 0.0)
        preview_width = int(args.get("width") or 512)
        preview_height = int(args.get("heightPixels") or 512)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"numeric arguments are invalid: {exc}") from exc
    if not (1.0 <= height <= 64.0):
        raise ValueError("height (studs) must be between 1 and 64")
    if not (8 <= max_cells <= imagemesh.MAX_CELLS):
        raise ValueError(f"maxCells must be between 8 and {imagemesh.MAX_CELLS}")
    if not (0 <= smooth <= 3):
        raise ValueError("smooth must be between 0 and 3")
    if preview_width < 64 or preview_height < 64 or preview_width > 1280 or preview_height > 1280:
        raise ValueError("width/heightPixels must be within 64..1280")
    position = args.get("position") or [0.0, 0.0, 0.0]
    if not isinstance(position, (list, tuple)) or len(position) != 3:
        raise ValueError("position must be [x, y, z]")
    try:
        position = [float(v) for v in position]
    except (TypeError, ValueError) as exc:
        raise ValueError("position values must be numbers") from exc
    collision_fidelity = str(args.get("collisionFidelity") or "Default")
    render_fidelity = str(args.get("renderFidelity") or "Automatic")
    if collision_fidelity not in meshgen.COLLISION_FIDELITIES:
        raise ValueError(f"collisionFidelity must be one of {meshgen.COLLISION_FIDELITIES}")
    if render_fidelity not in meshgen.RENDER_FIDELITIES:
        raise ValueError(f"renderFidelity must be one of {meshgen.RENDER_FIDELITIES}")

    data, hint, default_stem = _load_image_bytes(args)
    if len(data) > imagemesh.MAX_IMAGE_BYTES:
        raise ValueError(f"image is {len(data)} bytes; the cap is {imagemesh.MAX_IMAGE_BYTES}")
    width_px, height_px, rgba = imagemesh.decode_image_bytes(data, hint)
    analysis = imagemesh.analyse(
        rgba, width_px, height_px, mask=mask_mode, threshold=threshold,
        tolerance=tolerance, max_cells=max_cells)
    groups, shape_name = imagemesh.build_shape(
        analysis, shape, height=height, depth=depth, detail=detail, smooth=smooth)
    stats = meshgen.group_stats(groups)
    digest = meshgen.geometry_hash(groups)
    rig, rig_name = imagemesh.build_rig(analysis, groups, rig=rig_mode, height=height)

    default_name = f"ImageMesh_{re.sub(r'[^A-Za-z0-9]+', '', default_stem)[:40] or 'Model'}"
    model_name = re.sub(r"[^A-Za-z0-9_ -]+", "_", str(args.get("name") or default_name)).strip()
    model_name = (model_name or default_name)[:100]
    parent = str(args.get("parent") or "Workspace.ArenaMeshes").strip() or "Workspace.ArenaMeshes"
    if not re.fullmatch(r"[A-Za-z0-9_%. -]+", parent):
        raise ValueError("parent must be a dot-separated instance path")

    warnings = []
    files = {}
    want_files = bool(args.get("saveFiles", True))
    stem = f"image-{shape_name.lower()}-{stats['vertices']}v-{digest[:8]}"
    state_root = Path(os.environ.get("BRIDGE_STATE_DIR")
                      or (Path(__file__).resolve().parent / "bridge_state"))
    out_dir = state_root / "meshes"
    mask_png = imagemesh.mask_png(analysis)
    preview_png = meshgen.render_preview_png(groups, width=preview_width, height=preview_height)
    if want_files:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            obj_text = meshgen.obj_text(groups, name=stem)
            obj_path = out_dir / f"{stem}.obj"
            mtl_path = out_dir / f"{stem}.mtl"
            mask_path = out_dir / f"{stem}-mask.png"
            preview_path = out_dir / f"{stem}-preview.png"
            meta_path = out_dir / f"{stem}.json"
            obj_path.write_text(obj_text, encoding="utf-8")
            mtl_path.write_text(meshgen.mtl_text(groups), encoding="utf-8")
            mask_path.write_bytes(mask_png)
            preview_path.write_bytes(preview_png)
            meta = imagemesh.manifest(
                analysis, groups, rig, model_name,
                extra={"reconstruction": {"width": width_px, "height": height_px,
                                  "name": default_stem, "shape": shape_name,
                                  "detail": detail, "heightStuds": height, "depth": depth},
                       "parent": parent})
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            files.update({
                "obj": str(obj_path),
                "mtl": str(mtl_path),
                "mask": str(mask_path),
                "preview": str(preview_path),
                "metadata": str(meta_path),
                "objSha256": hashlib.sha256(obj_text.encode("utf-8")).hexdigest(),
            })
        except OSError as exc:
            warnings.append(f"Could not write mesh files under {out_dir}: {exc}")

    effective_mode = requested_mode
    if requested_mode == "studio" and client is None:
        raise ValueError("mode='studio' needs a Studio peer; use mode='auto' or mode='file'")
    if client is not None and getattr(client, "read_only", False):
        effective_mode = "file"
        warnings.append("This client is a read-only Inspector; the mesh was written to files and not built in Studio.")
    elif requested_mode == "auto" and client is None:
        effective_mode = "file"
        warnings.append("No Studio peer was given; only files, the mask and the preview were produced.")
    elif effective_mode == "file" and requested_mode != "file":
        pass

    studio = {"attempted": False, "status": "skipped", "reason": None}
    luau_report = None
    if effective_mode != "file" and client is not None:
        code = imagemesh.build_luau(
            groups, rig, parent=parent, model_name=model_name, position=position,
            rotation_y=rotation, anchored=bool(args.get("anchored", True)),
            can_collide=bool(args.get("canCollide", True)),
            cast_shadow=bool(args.get("castShadow", True)),
            collision_fidelity=collision_fidelity, render_fidelity=render_fidelity,
            replace_existing=bool(args.get("replaceExisting", True)),
        )
        check = mcp_core.check_luau_source(code, "image_to_mesh.lua")
        luau_report = {
            "syntaxOk": check.get("syntaxOk"),
            "undefinedGlobals": [g.get("symbol") for g in check.get("undefinedGlobals", [])],
            "toolchainAvailable": check.get("toolchainAvailable"),
            "bytes": check.get("bytes"),
            "target": "execute_luau", "dm": "edit",
        }
        if check.get("syntaxOk") is False:
            raise ValueError("generated Luau failed its own syntax check: "
                             + "; ".join(check.get("compileErrors", [])[:3]))
        if not check.get("toolchainAvailable"):
            warnings.append("No local Luau toolchain: the generated builder source was not statically checked.")
        studio["attempted"] = True
        try:
            result = mcp_core.execute_tool(client, "execute_luau", {
                "code": code, "dm": "edit", "validateSyntax": True,
                "timeout": 120, "peerId": peer_id,
            })
            value = result.get("value") if isinstance(result, dict) else None
            if value is None and isinstance(result, dict):
                returned = result.get("returned")
                if isinstance(returned, str) and returned.strip().startswith("{"):
                    try:
                        value = json.loads(returned)
                    except ValueError:
                        value = None
            if isinstance(value, dict):
                studio = dict(value)
                studio["attempted"] = True
                studio.setdefault("status", "unverified_response")
                if studio["status"] == "unverified_response":
                    warnings.append("The Studio call returned no mesh status; treat the model as unverified.")
            else:
                studio = {
                    "attempted": True,
                    "status": "unverified_response",
                    "detail": "execute_luau returned no structured status; the model is not proven in Studio.",
                    "returned": (result or {}).get("returned") if isinstance(result, dict) else None,
                }
                warnings.append("The Studio call returned no structured status; treat the model as unverified.")
        except mcp_core.GateError as exc:
            studio = {"attempted": True, "status": "confirmation_required",
                      "reason": getattr(exc, "reason", "confirm_required"),
                      "detail": getattr(exc, "message", str(exc))}
            warnings.append("The confirmation gate needs an operator decision before the build job runs; "
                            "files and the preview were still produced.")
        except mcp_core.NoPeerError as exc:
            if requested_mode == "studio":
                raise ValueError("Studio build failed: no Studio peer is connected") from exc
            studio = {"attempted": True, "status": "no_peer_or_error",
                      "detail": "no_peer: the bridge is up but no Studio peer is connected"}
            warnings.append("No Studio peer is connected; files and the preview were still produced.")
        except (mcp_core.BridgeTransportError, TimeoutError, ValueError) as exc:
            if requested_mode == "studio":
                raise ValueError(f"Studio build failed: {exc}") from exc
            studio = {"attempted": True, "status": "no_peer_or_error", "detail": str(exc)}
            warnings.append(f"Studio build was not possible ({exc}); files and preview were still produced.")
    elif effective_mode == "file" and requested_mode != "file":
        studio["reason"] = "forced_file_mode"
    if studio.get("status") == "no_peer_or_error" and requested_mode != "studio":
        effective_mode = "file"

    status = studio.get("status")
    next_steps = []
    if status == "created_skinned":
        next_steps.append(
            f"Select {parent}.{model_name} in Studio: one MeshPart plus {rig['stats']['bones']} Bone "
            "instances under the part, with an AnimationController/Animator ready. Poses are one Ctrl+Z "
            "because the whole build is a single execute_luau job.")
    elif status == "created":
        next_steps.append(
            f"{parent}.{model_name} exists as a plain MeshPart (no skinning). Static rigs have no bones; "
            "re-run with rig='humanoid' to get a skinned build.")
    elif status == "editable_mesh_unavailable":
        next_steps.append(
            "This Studio build lacks EditableMesh/CreateMeshPartAsync. Import the returned OBJ with "
            "Studio's 3D Importer, or run on a peer whose `mesh_capabilities` reports creation_verified.")
    elif status == "confirmation_required":
        next_steps.append("Approve the pending execute_luau confirmation, then re-run with mode='studio'.")
    elif status == "unverified_response":
        next_steps.append(
            "The peer answered without a mesh status, so nothing is proven in Studio. Run "
            "`mesh_capabilities` on it, or import the OBJ with the 3D Importer.")
    elif status in ("no_peer_or_error", "failed", "partial"):
        next_steps.append("Nothing is proven in Studio; the OBJ, the mask and the manifest are the fallback.")
    if files.get("obj"):
        next_steps.append(f"OBJ: {files['obj']} (Y up, studs) - import or inspect it offline.")
    if not next_steps:
        next_steps.append("Files only: OBJ/MTL, the mask PNG and the preview were written.")

    payload = {
        "ok": True,
        "schema": imagemesh.SCHEMA,
        "source": {"widthPixels": width_px, "heightPixels": height_px,
                   "mask": imagemesh.public_analysis(analysis)["mask"],
                   "aspect": analysis["aspect"], "symmetry": analysis["symmetry"],
                   "colour": list(analysis["colour"]["average"]),
                   "palette": [list(c) for c in analysis["colour"]["palette"]]},
        "mesh": {
            "name": model_name, "parent": parent, "shape": shape_name, "detail": detail,
            "heightStuds": height, "depth": depth,
            "stats": stats, "geometryHash": digest,
        },
        "rig": imagemesh.rig_summary(rig),
        "rigKind": rig_name,
        "mode": {"requested": requested_mode, "effective": effective_mode,
                 "studioAttempted": bool(studio.get("attempted"))},
        "files": files,
        "studio": studio,
        "luau": luau_report,
        "texturing": {"applied": False,
                      "reason": "Image-to-mesh in this build is silhouette geometry plus one material; "
                                "UVs/textures are a later stage. The manifest records the average colour "
                                "and palette for it."},
        "warnings": warnings,
        "nextSteps": next_steps,
    }
    payload["_mcp_image_png_b64"] = _b64.b64encode(preview_png).decode("ascii")
    return payload
