"""Local, persistent draft-place staging for the Arena Roblox Studio bridge.

Virtual Studio is deliberately an authoring/preflight workspace, not a Roblox
engine emulator. It stores immutable snapshots, runs deterministic geometry,
responsive-UI and available Luau-toolchain checks, produces offline viewport
renders, and exports a normal RBXLX file. The only route to Roblox Open Cloud is
the separate, explicit `publish_staged_place` operation in mcp_core.py.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


SCHEMA_VERSION = 1
MAX_STAGE_BYTES = 8 * 1024 * 1024
MAX_STAGE_RECORD_BYTES = 16 * 1024 * 1024
MAX_RBXLX_BYTES = 32 * 1024 * 1024
MAX_NODES = 5000
MAX_AUDIT_PARTS = 2000
MAX_STAGE_FILES = 100
MAX_SCRIPTS_DEFAULT = 50
MAX_SCRIPT_TIME_DEFAULT = 20.0
SUPPORTED_SERVICES = (
    "Workspace", "Players", "Lighting", "ReplicatedFirst", "ReplicatedStorage",
    "ServerScriptService", "ServerStorage", "StarterGui", "StarterPack",
    "StarterPlayer", "SoundService",
)
SCRIPT_CLASSES = frozenset(("Script", "LocalScript", "ModuleScript"))
_STAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,72}$")
_NODE_CLASS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
_LOCK = threading.RLock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _state_root() -> Path:
    raw = os.environ.get("BRIDGE_STATE_DIR")
    root = Path(raw).expanduser().resolve() if raw else (Path(__file__).resolve().parent / "bridge_state")
    return root / "virtual_studio"


def _stage_path(stage_id: str) -> Path:
    if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
        raise ValueError("stageId must contain only letters, numbers, underscores or hyphens")
    root = _state_root().resolve()
    path = root / f"{stage_id}.json"
    if path.parent != root:
        raise ValueError("stageId resolves outside the virtual studio workspace")
    return path


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"stage data must be finite JSON: {exc}") from exc


def content_hash(services: dict) -> str:
    return hashlib.sha256(_canonical_json(services)).hexdigest()


def _normalise_node(node: Any, counter: list[int], depth: int = 0) -> dict:
    if not isinstance(node, dict):
        raise ValueError("every staged instance must be a JSON object")
    if depth > 60:
        raise ValueError("staged hierarchy may not exceed 60 levels")
    counter[0] += 1
    if counter[0] > MAX_NODES:
        raise ValueError(f"staged hierarchy may contain at most {MAX_NODES} instances")

    name = node.get("name") or node.get("className") or node.get("class") or "Folder"
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise ValueError("instance name must be a non-empty string of at most 100 characters")
    class_name = node.get("className") or node.get("class") or "Folder"
    if not isinstance(class_name, str) or not _NODE_CLASS_RE.fullmatch(class_name):
        raise ValueError(f"invalid Roblox className: {class_name!r}")

    out = {"name": name, "className": class_name}
    properties = node.get("properties")
    structured_properties = node.get("structuredProperties")
    if properties is None:
        properties = {}
    if structured_properties is None:
        structured_properties = {}
    if not isinstance(properties, dict) or not isinstance(structured_properties, dict):
        raise ValueError(f"properties and structuredProperties on {name!r} must be objects")
    # Studio inspection returns some values in `structuredProperties`; merge those
    # into the canonical property bag because the RBXLX serializer consumes it.
    combined_properties = {**properties, **structured_properties}
    if combined_properties:
        out["properties"] = copy.deepcopy(combined_properties)
    attributes = node.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, dict):
            raise ValueError(f"attributes on {name!r} must be an object")
        out["attributes"] = copy.deepcopy(attributes)
    tags = node.get("tags")
    if tags is not None:
        if not isinstance(tags, list) or len(tags) > 64 or any(not isinstance(tag, str) or len(tag) > 80 for tag in tags):
            raise ValueError(f"tags on {name!r} must be an array of at most 64 short strings")
        out["tags"] = list(tags)
    source = node.get("source")
    if source is not None:
        if class_name not in SCRIPT_CLASSES:
            raise ValueError(f"source is only valid on Script, LocalScript or ModuleScript (got {class_name})")
        if not isinstance(source, str) or len(source.encode("utf-8")) > 512 * 1024:
            raise ValueError(f"script source on {name!r} must be a string of at most 512 KiB")
        out["source"] = source
    children = node.get("children") or []
    if not isinstance(children, list):
        raise ValueError(f"children on {name!r} must be an array")
    out["children"] = [_normalise_node(child, counter, depth + 1) for child in children]
    return out


def _normalise_service_payload(service: str, payload: Any, counter: list[int]) -> dict:
    if isinstance(payload, list):
        roots = payload
        props = {}
    elif isinstance(payload, dict):
        node_class = payload.get("className") or payload.get("class")
        node_name = payload.get("name")
        if node_class == service or node_name == service:
            service_node = _normalise_node(payload, counter)
            props = service_node.get("properties") or service_node.get("structuredProperties") or {}
            roots = service_node.get("children") or []
        elif "children" in payload and set(payload).issubset({"properties", "structuredProperties", "children", "name", "className", "class"}):
            props = payload.get("properties")
            structured = payload.get("structuredProperties")
            if props is None:
                props = {}
            if structured is None:
                structured = {}
            if not isinstance(props, dict) or not isinstance(structured, dict):
                raise ValueError(f"service {service!r} properties must be objects")
            props = {**props, **structured}
            roots = payload.get("children") or []
        else:
            props = {}
            roots = [payload]
    else:
        raise ValueError(f"service {service!r} must be an object or an array of root instances")
    if not isinstance(props, dict) or not isinstance(roots, list):
        raise ValueError(f"service {service!r} requires object properties and array children")
    normalized_roots = [_normalise_node(item, counter) for item in roots]
    result = {"properties": copy.deepcopy(props), "children": normalized_roots}
    return result


def normalize_services(*, services: Any = None, tree: Any = None) -> dict:
    """Normalize either a complete service map or a Workspace subtree."""
    counter = [0]
    if services is not None and tree is not None:
        raise ValueError("provide either services or tree, not both")
    if services is not None:
        if not isinstance(services, dict) or not services:
            raise ValueError("services must be a non-empty object keyed by Roblox service name")
        unknown = sorted(set(services) - set(SUPPORTED_SERVICES))
        if unknown:
            raise ValueError(f"unsupported staged service(s): {', '.join(map(str, unknown))}")
        if "Workspace" not in services:
            raise ValueError("services must include Workspace")
        result = {
            service: _normalise_service_payload(service, payload, counter)
            for service, payload in services.items()
        }
    else:
        if tree is None:
            raise ValueError("create requires a `tree` Workspace root or a complete `services` object")
        if isinstance(tree, list):
            roots = tree
            workspace_props = {}
            normalized_roots = [_normalise_node(item, counter) for item in roots]
        elif isinstance(tree, dict):
            cls = tree.get("className") or tree.get("class")
            name = tree.get("name")
            if cls == "Workspace" or name == "Workspace":
                root_node = _normalise_node(tree, counter)
                normalized_roots = root_node.get("children") or []
                workspace_props = root_node.get("properties") or root_node.get("structuredProperties") or {}
            else:
                normalized_roots = [_normalise_node(tree, counter)]
                workspace_props = {}
        else:
            raise ValueError("tree must be one Workspace root object or an array of Workspace children")
        result = {"Workspace": {"properties": copy.deepcopy(workspace_props), "children": normalized_roots}}

    # Keep the export shape complete and deterministic, even for a Workspace-only draft.
    for service in SUPPORTED_SERVICES:
        result.setdefault(service, {"properties": {}, "children": []})
    encoded = _canonical_json(result)
    if len(encoded) > MAX_STAGE_BYTES:
        raise ValueError(f"staged service tree exceeds the {MAX_STAGE_BYTES // (1024 * 1024)} MiB size limit")
    if counter[0] > MAX_NODES:
        raise ValueError(f"staged hierarchy may contain at most {MAX_NODES} instances")
    return result


def _atomic_write(path: Path, value: dict) -> None:
    raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if len(raw.encode("utf-8")) > MAX_STAGE_RECORD_BYTES:
        raise ValueError(f"virtual stage record exceeds the {MAX_STAGE_RECORD_BYTES // (1024 * 1024)} MiB storage limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(raw, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _read_stage(stage_id: str) -> dict:
    # Reads can self-heal persisted hashes/receipts. Serialize that read-repair
    # with every stage mutation so it cannot overwrite a newer atomic revision.
    with _LOCK:
        return _read_stage_locked(stage_id)


def _read_stage_locked(stage_id: str) -> dict:
    path = _stage_path(stage_id)
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError(f"virtual stage {stage_id!r} was not found")
    try:
        if path.stat().st_size > MAX_STAGE_RECORD_BYTES:
            raise ValueError(f"virtual stage {stage_id!r} exceeds the storage size limit")
        stage = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"could not read virtual stage {stage_id!r}: {exc}") from exc
    if not isinstance(stage, dict) or stage.get("schemaVersion") != SCHEMA_VERSION or stage.get("stageId") != stage_id:
        raise ValueError(f"virtual stage {stage_id!r} has an unsupported or inconsistent format")
    if not isinstance(stage.get("name"), str) or not stage["name"].strip() or len(stage["name"]) > 80:
        raise ValueError(f"virtual stage {stage_id!r} has an invalid name")
    if any(not isinstance(stage.get(key), str) or len(stage[key]) > 40 for key in ("createdAt", "updatedAt")):
        raise ValueError(f"virtual stage {stage_id!r} has invalid timestamps")
    revision = stage.get("revision", 1)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError(f"virtual stage {stage_id!r} has an invalid revision")
    if stage.get("simulation") is not None and not isinstance(stage.get("simulation"), dict):
        raise ValueError(f"virtual stage {stage_id!r} has an invalid simulation receipt")
    if stage.get("export") is not None and not isinstance(stage.get("export"), dict):
        raise ValueError(f"virtual stage {stage_id!r} has an invalid export receipt")
    if not isinstance(stage.get("services"), dict):
        raise ValueError(f"virtual stage {stage_id!r} has no service tree")
    # Re-validate persisted data on every read. Stage files are local workspace
    # state, not a trusted serialization boundary.
    try:
        stage["services"] = normalize_services(services=stage["services"])
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"virtual stage {stage_id!r} contains an invalid service tree: {exc}") from exc
    current_hash = content_hash(stage["services"])
    stale = stage.get("contentHash") != current_hash
    simulation = stage.get("simulation")
    export = stage.get("export")
    if simulation is not None and simulation.get("contentHash") != current_hash:
        stage["simulation"] = None
        stale = True
    if export is not None and export.get("contentHash") != current_hash:
        stage["export"] = None
        stale = True
    if stale:
        # Content is still readable, but any persisted simulation/export receipt is
        # invalidated immediately; publishing requires a fresh simulation.
        stage["contentHash"] = current_hash
        stage["updatedAt"] = _utc_now()
        _atomic_write(path, stage)
    return stage


def _save_stage(stage: dict) -> dict:
    stage["contentHash"] = content_hash(stage["services"])
    stage["updatedAt"] = _utc_now()
    _atomic_write(_stage_path(stage["stageId"]), stage)
    return stage


def _summary(stage: dict) -> dict:
    sim = stage.get("simulation") or {}
    return {
        "stageId": stage["stageId"],
        "name": stage["name"],
        "createdAt": stage["createdAt"],
        "updatedAt": stage["updatedAt"],
        "revision": stage.get("revision", 1),
        "contentHash": content_hash(stage["services"]),
        "simulationStatus": sim.get("status", "not_run"),
        "simulatedHash": sim.get("contentHash"),
        "exported": bool(stage.get("export")),
    }


def create_stage(name: str, *, services: Any = None, tree: Any = None) -> dict:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("stage name must be a non-empty string of at most 80 characters")
    service_map = normalize_services(services=services, tree=tree)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")[:28] or "draft"
    stage_id = f"{slug}_{uuid.uuid4().hex[:10]}"
    now = _utc_now()
    stage = {
        "schemaVersion": SCHEMA_VERSION,
        "stageId": stage_id,
        "name": name.strip(),
        "createdAt": now,
        "updatedAt": now,
        "revision": 1,
        "services": service_map,
        "contentHash": content_hash(service_map),
        "simulation": None,
        "export": None,
    }
    with _LOCK:
        root = _state_root()
        root.mkdir(parents=True, exist_ok=True)
        current = [path for path in root.glob("*.json") if path.is_file() and not path.is_symlink()]
        if len(current) >= MAX_STAGE_FILES:
            raise ValueError(f"virtual workspace contains {MAX_STAGE_FILES} drafts; delete one before creating another")
        _atomic_write(_stage_path(stage_id), stage)
    return {"ok": True, **_summary(stage), "instanceCount": sum(1 for _ in _walk_nodes(service_map))}


def update_stage(stage_id: str, *, services: Any = None, tree: Any = None) -> dict:
    """Replace a draft revision and invalidate prior simulation/export receipts.

    A `tree` update replaces only Workspace and preserves the other service trees;
    a `services` update replaces the complete staged service map.
    """
    if (services is None) == (tree is None):
        raise ValueError("update requires exactly one of `tree` or `services`")
    replacement_services = normalize_services(services=services) if services is not None else None
    replacement_workspace = normalize_services(tree=tree)["Workspace"] if tree is not None else None
    with _LOCK:
        stage = _read_stage(stage_id)
        if replacement_services is not None:
            service_map = replacement_services
        else:
            service_map = copy.deepcopy(stage["services"])
            service_map["Workspace"] = replacement_workspace
        previous_hash = content_hash(stage["services"])
        next_hash = content_hash(service_map)
        changed = previous_hash != next_hash
        if changed:
            stage["services"] = service_map
            stage["revision"] = int(stage.get("revision", 1)) + 1
            stage["simulation"] = None
            stage["export"] = None
            _save_stage(stage)
    return {"ok": True, **_summary(stage), "changed": changed,
            "instanceCount": sum(1 for _ in _walk_nodes(stage["services"]))}


def list_stages(limit: int = 50) -> dict:
    limit = max(1, min(int(limit), MAX_STAGE_FILES))
    root = _state_root()
    if not root.is_dir():
        return {"ok": True, "stages": [], "count": 0}
    stages = []
    for path in root.glob("*.json"):
        if path.is_symlink() or not path.is_file() or path.parent.resolve() != root.resolve():
            continue
        try:
            stage_id = path.stem
            stage = _read_stage(stage_id)
            stages.append(_summary(stage))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    stages.sort(key=lambda item: item.get("updatedAt", ""), reverse=True)
    return {"ok": True, "stages": stages[:limit], "count": len(stages)}


def _walk_nodes(services: dict):
    for service, payload in services.items():
        for child in (payload.get("children") or []):
            stack = [(child, service + "." + str(child.get("name") or "Instance"))]
            while stack:
                node, path = stack.pop()
                yield node, path
                for sub in reversed(node.get("children") or []):
                    stack.append((sub, path + "." + str(sub.get("name") or "Instance")))


def inspect_stage(stage_id: str, service: str = None, include_source: bool = False) -> dict:
    stage = _read_stage(stage_id)
    services = stage["services"]
    if service:
        if service not in services:
            raise ValueError(f"service {service!r} is not present in this stage")
        selected = {service: copy.deepcopy(services[service])}
    else:
        selected = copy.deepcopy(services)
    if not include_source:
        for node, _ in _walk_nodes(selected):
            node.pop("source", None)
    counts = {"instances": 0, "parts": 0, "scripts": 0}
    for node, _ in _walk_nodes(services):
        counts["instances"] += 1
        if node.get("className") in SCRIPT_CLASSES:
            counts["scripts"] += 1
        if node.get("className") in ("Part", "WedgePart", "CornerWedgePart", "TrussPart", "MeshPart", "UnionOperation", "SpawnLocation", "Seat", "VehicleSeat"):
            counts["parts"] += 1
    return {"ok": True, **_summary(stage), "counts": counts, "services": selected,
            "simulation": copy.deepcopy(stage.get("simulation"))}


def delete_stage(stage_id: str) -> dict:
    path = _stage_path(stage_id)
    with _LOCK:
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"virtual stage {stage_id!r} was not found")
        stage = _read_stage(stage_id)
        path.unlink()
    return {"ok": True, "deleted": stage_id, "name": stage.get("name")}


def _workspace_tree(services: dict) -> dict:
    payload = services.get("Workspace") or {"properties": {}, "children": []}
    return {
        "name": "Workspace",
        "className": "Workspace",
        "properties": copy.deepcopy(payload.get("properties") or {}),
        "children": copy.deepcopy(payload.get("children") or []),
    }


def simulate_services(services: dict, *, luau_check: Callable[[str, str], dict] | None = None,
                      script_limit: int = MAX_SCRIPTS_DEFAULT,
                      time_budget_seconds: float = MAX_SCRIPT_TIME_DEFAULT) -> dict:
    """Run deterministic, offline static checks; do not execute Luau or physics."""
    from scene_auditor import audit_3d_hierarchy
    from viewport_renderer import collect_parts_from_tree
    from ui_linter import run_multi_viewport_audit

    workspace = _workspace_tree(services)
    parts = collect_parts_from_tree(workspace)
    errors = []
    warnings = []
    if len(parts) > MAX_AUDIT_PARTS:
        scene = {"passed": False, "errorCount": 1, "warningCount": 0,
                 "issues": [{"severity": "error", "code": "VIRTUAL_AUDIT_PART_LIMIT",
                             "message": f"The offline scene audit is capped at {MAX_AUDIT_PARTS} parts; draft contains {len(parts)}."}],
                 "totalPartsAudited": 0}
        errors.append(scene["issues"][0])
    else:
        scene = audit_3d_hierarchy(workspace)
        errors.extend(issue for issue in scene.get("issues", []) if issue.get("severity") == "error")
        warnings.extend(issue for issue in scene.get("issues", []) if issue.get("severity") != "error")

    script_records = []
    scripts = [(node, path) for node, path in _walk_nodes(services) if node.get("className") in SCRIPT_CLASSES]
    started = time.monotonic()
    checked_count = 0
    for node, path in scripts:
        if checked_count >= script_limit or time.monotonic() - started >= time_budget_seconds:
            break
        source = node.get("source")
        if not isinstance(source, str):
            script_records.append({"path": path, "className": node.get("className"), "status": "source_missing"})
            warnings.append({"code": "SCRIPT_SOURCE_MISSING", "path": path,
                             "message": "Script source was not included in this staged tree; it was not validated."})
            continue
        checked_count += 1
        result = luau_check(source, path + ".lua") if luau_check else {
            "syntaxOk": True, "toolchainAvailable": False, "checksPerformed": {"syntax": False},
            "warnings": ["No Luau checker was supplied."],
        }
        checks = result.get("checksPerformed") or {}
        syntax_measured = bool(checks.get("syntax") or result.get("backend") == "studio-loadstring")
        syntax_failed = result.get("syntaxOk") is False and syntax_measured
        globals_failed = bool(result.get("undefinedGlobals"))
        status = "fail" if syntax_failed or globals_failed else "pass" if syntax_measured else "unverified"
        record = {"path": path, "className": node.get("className"), "status": status,
                  "backend": result.get("backend"), "syntaxMeasured": syntax_measured,
                  "compileErrors": list(result.get("compileErrors") or [])[:8],
                  "undefinedGlobals": list(result.get("undefinedGlobals") or [])[:12]}
        script_records.append(record)
        if status == "fail":
            errors.append({"code": "LUAU_CHECK_FAILED", "path": path,
                           "message": "Staged script has a syntax error or undefined global.",
                           "details": record})
        elif status == "unverified":
            warnings.append({"code": "LUAU_CHECK_UNAVAILABLE", "path": path,
                             "message": "No local Luau syntax check completed for this script."})
        if time.monotonic() - started >= time_budget_seconds:
            break

    unchecked = max(0, len(scripts) - len(script_records))
    if unchecked:
        warnings.append({"code": "SCRIPT_CHECK_BUDGET", "message": f"{unchecked} scripts were not checked because the configured count/time budget was reached."})

    starter_gui = services.get("StarterGui") or {"children": []}
    ui_children = starter_gui.get("children") or []
    ui = run_multi_viewport_audit(ui_children, ["desktop", "tablet", "mobile"]) if ui_children else {
        "ok": True, "totalIssues": 0, "measuredFrom": "none", "viewports": {}}
    for viewport in (ui.get("viewports") or {}).values():
        errors.extend(issue for issue in viewport.get("issues", []) if issue.get("severity") == "error")
        warnings.extend(issue for issue in viewport.get("issues", []) if issue.get("severity") != "error")

    mesh_parts = sum(1 for part in parts if part.get("isMesh"))
    perf_warnings = []
    if len(parts) > 500:
        perf_warnings.append({"code": "PART_COUNT_HEURISTIC", "message": f"{len(parts)} renderable parts may warrant device profiling; this is a rough budget warning, not an FPS estimate."})
        warnings.extend(perf_warnings)
    if len(scripts) > 50:
        warnings.append({"code": "SCRIPT_COUNT_HEURISTIC", "message": f"{len(scripts)} scripts exist in the draft; profile startup and runtime work in Studio."})

    return {
        "status": "passed" if not errors else "blocked",
        "passed": not errors,
        "engine": "static_preflight_harness",
        "engineLimitations": [
            "No Roblox Luau VM, physics solver, replication, network ownership, or live rendering is executed by this virtual run.",
            "Use a private Roblox Studio test place and Play Solo / multiplayer tests before publishing a production place.",
            "Part-count notices are heuristics; they are not measured frame-rate or memory results.",
        ],
        "summary": {"errors": len(errors), "warnings": len(warnings), "parts": len(parts),
                    "meshParts": mesh_parts, "scripts": len(scripts), "scriptsChecked": checked_count},
        "sceneAudit": scene,
        "uiAudit": ui,
        "scripts": script_records,
        "errors": errors,
        "warnings": warnings,
        "simulatedAt": _utc_now(),
    }


def simulate_stage(stage_id: str, *, luau_check: Callable[[str, str], dict] | None = None,
                   script_limit: int = MAX_SCRIPTS_DEFAULT,
                   time_budget_seconds: float = MAX_SCRIPT_TIME_DEFAULT) -> dict:
    if isinstance(script_limit, bool) or not isinstance(script_limit, int) or not 1 <= script_limit <= 200:
        raise ValueError("scriptLimit must be an integer between 1 and 200")
    if isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)) or not 1 <= float(time_budget_seconds) <= 60:
        raise ValueError("timeBudgetSeconds must be between 1 and 60")
    with _LOCK:
        stage = _read_stage(stage_id)
        current_hash = content_hash(stage["services"])
        report = simulate_services(stage["services"], luau_check=luau_check,
                                   script_limit=script_limit,
                                   time_budget_seconds=float(time_budget_seconds))
        stage["simulation"] = {"contentHash": current_hash, **report}
        _save_stage(stage)
    return {"ok": True, **_summary(stage), "simulation": report}


def render_stage(stage_id: str, *, width: int = 680, height: int = 360,
                 preset: str = "perspective", quality: str = "balanced",
                 include_hud: bool = True, show_labels: bool = True,
                 show_grid: bool = True, yaw: float = 0.0, pitch: float = 0.0,
                 zoom: float = 1.0) -> tuple[bytes, dict]:
    from viewport_renderer import render_scene_png

    stage = _read_stage(stage_id)
    ws_tree = _workspace_tree(stage["services"])
    starter_gui = stage["services"].get("StarterGui") or {"children": []}
    lighting = stage["services"].get("Lighting") or {"properties": {}}
    png, meta = render_scene_png(
        ws_tree,
        gui_tree=starter_gui.get("children") or [],
        lighting_props=lighting.get("properties") or {},
        width=width,
        height=height,
        camera_preset=preset,
        include_hud=include_hud,
        show_labels=show_labels,
        show_grid=show_grid,
        yaw_offset_deg=yaw,
        pitch_offset_deg=pitch,
        zoom=zoom,
        quality=quality,
    )
    meta.update({"stageId": stage_id, "contentHash": content_hash(stage["services"]),
                 "source": "virtual_stage"})
    return png, meta


def export_stage(stage_id: str, output_file: str | None = None) -> dict:
    from rbxmx_pipeline import serialize_place_to_rbxlx

    with _LOCK:
        stage = _read_stage(stage_id)
        current_hash = content_hash(stage["services"])
        if output_file:
            path = Path(output_file).expanduser().resolve()
        else:
            path = _state_root() / f"{stage_id}.rbxlx"
            path = path.resolve()
        xml = serialize_place_to_rbxlx(stage["services"])
        raw = xml.encode("utf-8")
        if len(raw) > MAX_RBXLX_BYTES:
            raise ValueError(f"generated RBXLX exceeds the {MAX_RBXLX_BYTES // (1024 * 1024)} MiB export limit")
        artifact_sha256 = hashlib.sha256(raw).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(raw)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        stage["export"] = {"path": str(path), "contentHash": current_hash,
                           "artifactSha256": artifact_sha256, "bytes": len(raw),
                           "exportedAt": _utc_now()}
        _save_stage(stage)
    return {"ok": True, **_summary(stage), "outputFile": str(path), "bytes": len(raw),
            "artifactSha256": artifact_sha256,
            "servicesExported": list(stage["services"]),
            "format": "Roblox XML place (RBXLX)",
            "note": "Open the file in Roblox Studio and run a private playtest before any production publish."}


def publish_preflight(stage_id: str, expected_hash: str, confirm_publish: bool) -> dict:
    if confirm_publish is not True:
        raise ValueError("confirmPublish=true is required; this uploads a place file to Roblox Open Cloud")
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
        raise ValueError("expectedHash must be the 64-character contentHash returned by simulate/inspect")
    with _LOCK:
        stage = _read_stage(stage_id)
        current_hash = content_hash(stage["services"])
        if expected_hash != current_hash:
            raise ValueError("stage content changed since review; inspect and simulate it again before publishing")
        simulation = stage.get("simulation") or {}
        if simulation.get("status") != "passed" or simulation.get("contentHash") != current_hash:
            raise ValueError("publishing requires a passing virtual_studio simulation for the exact current contentHash")
        return stage
