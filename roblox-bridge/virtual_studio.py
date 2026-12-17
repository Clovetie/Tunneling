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
import stat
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
MAX_MANIFEST_BYTES = 64 * 1024
MAX_NODES = 5000
MAX_AUDIT_PARTS = 2000
MAX_STAGE_FILES = 100
MAX_SCRIPTS_DEFAULT = 50
MAX_SCRIPT_TIME_DEFAULT = 20.0
MAX_SECURITY_SOURCE_BYTES = 4 * 1024 * 1024
MAX_DEPENDENCY_REFERENCES = 10_000
_SECURITY_RULES = (
    ("DYNAMIC_CODE_EXECUTION", "Dynamic code execution", "high", re.compile(r"\bloadstring\s*\(", re.I),
     "Review dynamic source execution; it can turn data or remote content into executable code."),
    ("NUMERIC_ASSET_REQUIRE", "Numeric asset require", "high", re.compile(r"\brequire\s*\(\s*\d+\s*\)", re.I),
     "Review externally hosted module IDs and pin/inspect the module before use."),
    ("DYNAMIC_ENVIRONMENT_ACCESS", "Dynamic environment access", "medium", re.compile(r"\b(?:getfenv|setfenv)\s*\(", re.I),
     "Environment mutation can obscure dependencies and trust boundaries."),
    ("HARDCODED_CREDENTIAL_ASSIGNMENT", "Possible embedded credential", "high",
     re.compile(r"\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password|webhook)\s*=\s*[\"'][^\"'\r\n]{12,}[\"']", re.I),
     "A credential-like assignment appears in source; rotate any real secret and move it to an approved secret store."),
    ("INSECURE_HTTP_URL", "Insecure HTTP URL", "medium", re.compile(r"\bhttp://[^\s\"']+", re.I),
     "Plain HTTP may expose data in transit; verify that the endpoint is intentional and trusted."),
    ("HTTP_SERVICE_REQUEST", "Outbound HttpService request", "review",
     re.compile(r"\bHttpService\s*:\s*(?:GetAsync|PostAsync|RequestAsync)\s*\(", re.I),
     "Review external requests, response validation, rate limits, and data minimization."),
    ("INSERT_SERVICE_LOAD_ASSET", "InsertService asset load", "review",
     re.compile(r"\bInsertService\s*:\s*LoadAsset\s*\(", re.I),
     "Review asset provenance, permissions, and whether inserted content is trusted."),
    ("CLIENT_REMOTE_REQUEST", "Client remote request", "info",
     re.compile(r"\b[A-Za-z_]\w*\s*:\s*(?:FireServer|InvokeServer)\s*\(", re.I),
     "Client-originated arguments must be validated and authorized on the server."),
    ("SERVER_REMOTE_EVENT_HANDLER", "Server remote event handler", "review",
     re.compile(r"\.\s*OnServerEvent\s*:\s*Connect\s*\(", re.I),
     "Review server-side type, ownership, range, rate, and permission checks for each client argument."),
    ("SERVER_REMOTE_FUNCTION_HANDLER", "Server remote function handler", "review",
     re.compile(r"\.\s*OnServerInvoke\s*=", re.I),
     "Review server-side validation, authorization, and bounded work for client invocations."),
    ("TELEPORT_SERVICE_CALL", "TeleportService call", "review",
     re.compile(r"\bTeleportService\s*:\s*(?:Teleport|TeleportAsync|TeleportToPrivateServer)\s*\(", re.I),
     "Review destination IDs, failure handling, and user/session authorization."),
    ("NETWORK_OWNERSHIP_OVERRIDE", "Network ownership override", "review",
     re.compile(r"\bSetNetworkOwner\s*\(", re.I),
     "Review whether client network ownership is appropriate for the affected physics assembly."),
    ("DATASTORE_SERVICE_ACCESS", "DataStore service access", "info",
     re.compile(r"\bDataStoreService\s*:\s*(?:GetDataStore|GetOrderedDataStore)\s*\(", re.I),
     "Review key design, budgets, retries, and privacy for persisted player data."),
    ("DATASTORE_WRITE_WITHOUT_PCALL", "DataStore write without visible pcall", "review", None,
     "A write call exists but no pcall/xpcall was found anywhere in this script; this is a heuristic, not control-flow analysis."),
    ("PURCHASE_PROMPT", "Marketplace purchase prompt", "review",
     re.compile(r"\b(?:PromptProductPurchase|PromptGamePassPurchase|PromptPurchase)\s*\(", re.I),
     "Review server-side receipt fulfillment and ensure client prompts cannot grant rewards directly."),
    ("RECEIPT_HANDLER", "Marketplace receipt handler", "info",
     re.compile(r"\bProcessReceipt\s*=", re.I),
     "Verify receipt processing is idempotent and grants products only after a confirmed receipt."),
    ("UNBOUNDED_LOOP_NO_YIELD", "Potential loop without task yield", "review", None,
     "A `while true do` loop was found without any task.wait/yield call in the script; review for CPU or server stalls."),
    ("FRAME_EVENT_HANDLER", "Per-frame RunService handler", "info",
     re.compile(r"\b(?:Heartbeat|Stepped|RenderStepped)\s*:\s*Connect\s*\(", re.I),
     "Profile per-frame work on target devices and disconnect handlers when their owner is destroyed."),
    ("BACKGROUND_TASK_CREATION", "Background task creation", "info",
     re.compile(r"\b(?:task\.(?:spawn|defer)|coroutine\.wrap)\s*\(", re.I),
     "Ensure background work has bounded lifetime, cancellation, and error handling."),
    ("TODO_FIXME_MARKER", "Unresolved TODO/FIXME marker", "info",
     re.compile(r"\b(?:TODO|FIXME|HACK)\b", re.I),
     "Confirm the marker is resolved or tracked before release."),
)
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


def clone_stage(stage_id: str, name: str = None) -> dict:
    """Fork a draft's current content without carrying over its receipts."""
    source = _read_stage(stage_id)
    clone_name = name if name is not None else (source["name"][:74].rstrip() + " copy")
    if not isinstance(clone_name, str) or not clone_name.strip() or len(clone_name.strip()) > 80:
        raise ValueError("clone name must be a non-empty string of at most 80 characters")
    cloned = create_stage(clone_name, services=copy.deepcopy(source["services"]))
    cloned["clonedFrom"] = {"stageId": stage_id, "contentHash": content_hash(source["services"])}
    return cloned


def restore_stage(stage_id: str, base_stage_id: str, expected_hash: str,
                  expected_base_hash: str, confirm_restore: bool) -> dict:
    """Replace a draft with a reviewed baseline, guarded by the target's observed hash."""
    if confirm_restore is not True:
        raise ValueError("confirmRestore=true is required to replace the target draft")
    if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
        raise ValueError("stageId must contain only letters, numbers, underscores or hyphens")
    if not isinstance(base_stage_id, str) or not _STAGE_ID_RE.fullmatch(base_stage_id):
        raise ValueError("baseStageId must contain only letters, numbers, underscores or hyphens")
    if stage_id == base_stage_id:
        raise ValueError("stageId and baseStageId must identify different drafts")
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
        raise ValueError("expectedHash must be the 64-character contentHash of the target draft")
    if not isinstance(expected_base_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_base_hash):
        raise ValueError("expectedBaseHash must be the 64-character contentHash of the baseline draft")
    with _LOCK:
        target = _read_stage_locked(stage_id)
        baseline = _read_stage_locked(base_stage_id)
        current_hash = content_hash(target["services"])
        baseline_hash = content_hash(baseline["services"])
        if expected_hash != current_hash:
            raise ValueError("target draft changed since review; diff it again before restoring")
        if expected_base_hash != baseline_hash:
            raise ValueError("baseline draft changed since review; diff it again before restoring")
        changed = baseline_hash != current_hash
        if changed:
            target["services"] = copy.deepcopy(baseline["services"])
            target["revision"] = int(target.get("revision", 1)) + 1
            target["simulation"] = None
            target["export"] = None
            _save_stage(target)
    return {"ok": True, **_summary(target), "changed": changed,
            "restoredFrom": {"stageId": base_stage_id, "contentHash": baseline_hash}}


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


def stage_manifest(stage_id: str) -> dict:
    """Return a compact, source-free evidence manifest for a staged draft."""
    stage = _read_stage(stage_id)
    current_hash = content_hash(stage["services"])
    simulation = stage.get("simulation") if isinstance(stage.get("simulation"), dict) else {}
    export = stage.get("export") if isinstance(stage.get("export"), dict) else {}
    simulation_has_receipt = bool(simulation)
    simulation_matches = simulation_has_receipt and simulation.get("contentHash") == current_hash
    simulation_status = simulation.get("status")
    if not simulation_has_receipt:
        simulation_status = "not_run"
    elif not simulation_matches:
        simulation_status = "stale"
    elif simulation_status not in ("passed", "blocked"):
        simulation_status = "invalid"
    summary = simulation.get("summary") if simulation_matches and isinstance(simulation.get("summary"), dict) else {}
    safe_summary = {}
    for key in ("errors", "warnings", "parts", "meshParts", "scripts", "scriptsChecked"):
        value = summary.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_NODES * 10:
            safe_summary[key] = value
    script_statuses = {key: 0 for key in ("pass", "fail", "unverified", "source_missing")}
    script_rows = simulation.get("scripts") if simulation_matches and isinstance(simulation.get("scripts"), list) else []
    for row in script_rows[:MAX_NODES]:
        if isinstance(row, dict) and row.get("status") in script_statuses:
            script_statuses[row["status"]] += 1
    export_hash = export.get("artifactSha256")
    if not isinstance(export_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", export_hash):
        export_hash = None
    export_bytes = export.get("bytes")
    if isinstance(export_bytes, bool) or not isinstance(export_bytes, int) or not 0 <= export_bytes <= MAX_RBXLX_BYTES:
        export_bytes = None
    export_matches = bool(export) and export.get("contentHash") == current_hash
    manifest = {
        "schema": "arena-virtual-studio-manifest/1",
        "generatedAt": _utc_now(),
        "stage": {
            "stageId": stage["stageId"], "name": stage["name"],
            "revision": stage.get("revision", 1), "createdAt": stage["createdAt"],
            "updatedAt": stage["updatedAt"], "contentHash": current_hash,
            "instanceCount": sum(1 for _ in _walk_nodes(stage["services"])),
        },
        "preflight": {
            "status": simulation_status,
            "matchesCurrentContent": bool(simulation_matches),
            "passed": bool(simulation_matches and simulation_status == "passed"),
            "engine": simulation.get("engine") if simulation_matches and isinstance(simulation.get("engine"), str) else None,
            "summary": safe_summary,
            "scriptStatuses": script_statuses,
            "checkedAt": simulation.get("simulatedAt") if simulation_matches and isinstance(simulation.get("simulatedAt"), str) else None,
        },
        "artifact": {
            "recorded": bool(export), "matchesCurrentContent": bool(export_matches),
            "sha256": export_hash, "bytes": export_bytes,
            "exportedAt": export.get("exportedAt") if isinstance(export.get("exportedAt"), str) else None,
            "format": "Roblox XML place (RBXLX)" if export else None,
            "note": "This reports the stored export receipt; it does not re-read or verify artifact bytes.",
        },
        "limits": [
            "This manifest records local static preflight/export evidence, not Roblox engine or live Studio acceptance.",
            "No script source, local artifact path, credentials, Universe ID or Place ID is included.",
        ],
    }
    manifest["manifestSha256"] = hashlib.sha256(_canonical_json(manifest)).hexdigest()
    return {"ok": True, **manifest}


def _manifest_path(stage_id: str) -> Path:
    if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
        raise ValueError("stageId must contain only letters, numbers, underscores or hyphens")
    root = _state_root().resolve()
    manifest_root = root / "manifests"
    path = manifest_root / f"{stage_id}.json"
    if path.parent != manifest_root:
        raise ValueError("stageId resolves outside the manifest workspace")
    return path


def save_stage_manifest(stage_id: str) -> dict:
    """Persist the portable source-free manifest under the private draft workspace."""
    with _LOCK:
        response = stage_manifest(stage_id)
        manifest = {key: value for key, value in response.items() if key != "ok"}
        stored_size = len((json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))
        if stored_size > MAX_MANIFEST_BYTES:
            raise ValueError(f"release manifest exceeds the {MAX_MANIFEST_BYTES} byte storage limit")
        path = _manifest_path(stage_id)
        _atomic_write(path, manifest)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    return {"ok": True, "saved": True, "manifestFile": path.name,
            "bytes": stored_size, "manifestSha256": manifest["manifestSha256"],
            "contentHash": manifest["stage"]["contentHash"],
            "note": "The filename is relative to the private virtual_studio/manifests directory; no artifact path is exposed."}


def verify_saved_manifest(stage_id: str, expected_sha256: str) -> dict:
    """Verify the saved manifest digest, identity and freshness without exposing its path."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise ValueError("manifestSha256 must be a lowercase 64-character SHA-256 value")
    with _LOCK:
        stage = _read_stage_locked(stage_id)
        path = _manifest_path(stage_id)
        if path.is_symlink() or not path.is_file():
            return {"ok": True, "verified": False, "status": "missing",
                    "manifestSha256": expected_sha256, "issues": ["MANIFEST_NOT_FOUND"]}
        try:
            if path.stat().st_size > MAX_MANIFEST_BYTES:
                return {"ok": True, "verified": False, "status": "invalid",
                        "manifestSha256": expected_sha256, "issues": ["MANIFEST_SIZE_LIMIT"]}
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
            return {"ok": True, "verified": False, "status": "invalid",
                    "manifestSha256": expected_sha256, "issues": ["MANIFEST_UNREADABLE"]}
        if not isinstance(saved, dict):
            return {"ok": True, "verified": False, "status": "invalid",
                    "manifestSha256": expected_sha256, "issues": ["MANIFEST_SHAPE_INVALID"]}
        stored_sha256 = saved.get("manifestSha256")
        unsigned = {key: value for key, value in saved.items() if key != "manifestSha256"}
        try:
            calculated = hashlib.sha256(_canonical_json(unsigned)).hexdigest()
        except (TypeError, ValueError, RecursionError):
            calculated = None
        digest_valid = isinstance(stored_sha256, str) and bool(re.fullmatch(r"[a-f0-9]{64}", stored_sha256)) and stored_sha256 == calculated
        expected_matches = stored_sha256 == expected_sha256
        identity_valid = (saved.get("schema") == "arena-virtual-studio-manifest/1" and
                          isinstance(saved.get("stage"), dict) and saved["stage"].get("stageId") == stage_id)
        current_hash = content_hash(stage["services"])
        current_match = identity_valid and saved["stage"].get("contentHash") == current_hash
        if not digest_valid or not identity_valid:
            status = "invalid"
            issues = ["MANIFEST_DIGEST_INVALID"] if not digest_valid else ["MANIFEST_STAGE_MISMATCH"]
        elif not expected_matches:
            status = "digest_mismatch"
            issues = ["EXPECTED_DIGEST_MISMATCH"]
        elif not current_match:
            status = "stale"
            issues = ["STAGE_CONTENT_CHANGED"]
        else:
            status = "verified"
            issues = []
        return {"ok": True, "verified": status == "verified", "status": status,
                "stageId": stage_id, "manifestSha256": stored_sha256 if digest_valid else None,
                "expectedSha256Matches": bool(expected_matches),
                "matchesCurrentContent": bool(current_match), "issues": issues,
                "note": "A SHA-256 checksum detects edits but does not authenticate who created the manifest."}


def verify_export(stage_id: str) -> dict:
    """Read back an RBXLX receipt from an allowed root and verify its bytes."""
    with _LOCK:
        stage = _read_stage_locked(stage_id)
        current_hash = content_hash(stage["services"])
        export = stage.get("export") if isinstance(stage.get("export"), dict) else None
        if not export:
            return {"ok": True, "verified": False, "status": "no_receipt",
                    "stageId": stage_id, "contentHash": current_hash,
                    "issues": ["EXPORT_RECEIPT_MISSING"]}
        receipt_hash = export.get("artifactSha256")
        if not isinstance(receipt_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", receipt_hash):
            return {"ok": True, "verified": False, "status": "invalid_receipt",
                    "stageId": stage_id, "contentHash": current_hash,
                    "issues": ["EXPORT_HASH_INVALID"]}
        receipt_bytes = export.get("bytes")
        if isinstance(receipt_bytes, bool) or not isinstance(receipt_bytes, int) or not 0 <= receipt_bytes <= MAX_RBXLX_BYTES:
            return {"ok": True, "verified": False, "status": "invalid_receipt",
                    "stageId": stage_id, "contentHash": current_hash,
                    "receiptSha256": receipt_hash, "issues": ["EXPORT_SIZE_INVALID"]}
        if export.get("contentHash") != current_hash:
            return {"ok": True, "verified": False, "status": "stale_receipt",
                    "stageId": stage_id, "contentHash": current_hash,
                    "receiptSha256": receipt_hash, "receiptBytes": receipt_bytes,
                    "issues": ["EXPORT_CONTENT_HASH_STALE"]}
        raw_path = export.get("path")
        if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 4096 or "\x00" in raw_path:
            return {"ok": True, "verified": False, "status": "unavailable",
                    "stageId": stage_id, "contentHash": current_hash,
                    "receiptSha256": receipt_hash, "receiptBytes": receipt_bytes,
                    "issues": ["EXPORT_PATH_UNAVAILABLE"]}
        try:
            candidate = Path(raw_path).expanduser()
            if candidate.is_symlink():
                raise ValueError("symbolic-link artifacts are not verified")
            resolved = candidate.resolve(strict=True)
            state_root = _state_root().resolve()
            if resolved != state_root and state_root not in resolved.parents:
                from mcp_core import safe_import_path
                resolved = safe_import_path(str(resolved), must_exist=True, suffixes=(".rbxlx",))
            if resolved.suffix.lower() != ".rbxlx":
                raise ValueError("artifact format is not RBXLX")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(resolved), flags)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RBXLX_BYTES:
                    raise ValueError("artifact type or size is outside the verification limit")
                raw = handle.read(MAX_RBXLX_BYTES + 1)
            if len(raw) > MAX_RBXLX_BYTES:
                raise ValueError("artifact exceeds the verification size limit")
        except (OSError, RuntimeError, TypeError, ValueError):
            return {"ok": True, "verified": False, "status": "unavailable",
                    "stageId": stage_id, "contentHash": current_hash,
                    "receiptSha256": receipt_hash, "receiptBytes": receipt_bytes,
                    "issues": ["ARTIFACT_UNAVAILABLE_OR_UNSAFE"]}
        actual_hash = hashlib.sha256(raw).hexdigest()
        size_matches = len(raw) == receipt_bytes
        hash_matches = actual_hash == receipt_hash
        verified = size_matches and hash_matches
        issues = []
        if not size_matches:
            issues.append("ARTIFACT_SIZE_MISMATCH")
        if not hash_matches:
            issues.append("ARTIFACT_HASH_MISMATCH")
        return {"ok": True, "verified": verified,
                "status": "verified" if verified else "mismatch",
                "stageId": stage_id, "contentHash": current_hash,
                "receiptSha256": receipt_hash, "actualSha256": actual_hash,
                "receiptBytes": receipt_bytes, "actualBytes": len(raw),
                "sizeMatches": size_matches, "sha256Matches": hash_matches,
                "issues": issues,
                "note": "This verifies stored bytes only; it does not prove Roblox engine or Studio acceptance."}


def instance_inventory(stage_id: str, *, cursor: int = 0, limit: int = 100,
                      service: str = None, class_name: str = None,
                      name_contains: str = None, tag: str = None) -> dict:
    """Page a value-free inventory of staged instances with stable duplicate-name paths."""
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_NODES:
        raise ValueError(f"cursor must be an integer between 0 and {MAX_NODES}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if service is not None and service not in SUPPORTED_SERVICES:
        raise ValueError("service must be a supported staged Roblox service")
    if class_name is not None and (not isinstance(class_name, str) or not _NODE_CLASS_RE.fullmatch(class_name)):
        raise ValueError("className must be a valid Roblox class identifier")
    if name_contains is not None and (not isinstance(name_contains, str) or len(name_contains) > 100):
        raise ValueError("nameContains must be a string of at most 100 characters")
    if tag is not None and (not isinstance(tag, str) or not tag.strip() or len(tag) > 80):
        raise ValueError("tag must be a non-empty string of at most 80 characters")
    stage = _read_stage(stage_id)
    rows = []
    for service_name in sorted(stage["services"]):
        if service and service != service_name:
            continue
        roots = _diff_child_entries(stage["services"][service_name].get("children") or [])
        stack = [(node, f"/{service_name}/{segment}") for _, node, segment in reversed(roots)]
        while stack:
            node, path = stack.pop()
            node_tags = node.get("tags") if isinstance(node.get("tags"), list) else []
            if ((class_name is None or node.get("className") == class_name) and
                    (name_contains is None or name_contains.casefold() in node.get("name", "").casefold()) and
                    (tag is None or tag in node_tags)):
                rows.append({"path": path, "service": service_name,
                             "name": node.get("name"), "className": node.get("className"),
                             "childCount": len(node.get("children") or []),
                             "tags": list(node_tags), "hasSource": isinstance(node.get("source"), str)})
            children = _diff_child_entries(node.get("children") or [])
            for _, child, segment in reversed(children):
                stack.append((child, path + "/" + segment))
    rows.sort(key=lambda row: row["path"])
    page = rows[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    total_instances = sum(1 for _ in _walk_nodes(stage["services"]))
    return {"ok": True, "stageId": stage_id, "contentHash": content_hash(stage["services"]),
            "filters": {"service": service, "className": class_name,
                        "nameContains": name_contains, "tag": tag},
            "summary": {"totalInstances": total_instances, "matches": len(rows),
                        "returned": len(page), "cursor": cursor,
                        "nextCursor": next_cursor if next_cursor < len(rows) else None},
            "instances": page,
            "note": "Property values and script source are not returned; duplicate sibling names include one-based occurrence paths."}


def script_inventory(stage_id: str, *, cursor: int = 0, limit: int = 100) -> dict:
    """List staged scripts with hashes and sizes, never returning their source."""
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_NODES:
        raise ValueError(f"cursor must be an integer between 0 and {MAX_NODES}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    stage = _read_stage(stage_id)
    rows = []
    for service in sorted(stage["services"]):
        roots = _diff_child_entries(stage["services"][service].get("children") or [])
        stack = [(node, f"/{service}/{segment}") for _, node, segment in reversed(roots)]
        while stack:
            node, path = stack.pop()
            if node.get("className") in SCRIPT_CLASSES:
                source = node.get("source")
                encoded = source.encode("utf-8") if isinstance(source, str) else None
                rows.append({
                    "path": path, "className": node["className"],
                    "sourceStatus": "present" if encoded is not None else "missing",
                    "sourceBytes": len(encoded) if encoded is not None else None,
                    "lineCount": (source.count("\n") + 1) if isinstance(source, str) and source else 0,
                    "sourceSha256": hashlib.sha256(encoded).hexdigest() if encoded is not None else None,
                })
            children = _diff_child_entries(node.get("children") or [])
            for _, child, segment in reversed(children):
                stack.append((child, path + "/" + segment))
    rows.sort(key=lambda row: row["path"])
    page = rows[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    return {"ok": True, "stageId": stage_id, "contentHash": content_hash(stage["services"]),
            "summary": {"totalScripts": len(rows),
                        "withSource": sum(1 for row in rows if row["sourceStatus"] == "present"),
                        "sourceMissing": sum(1 for row in rows if row["sourceStatus"] == "missing"),
                        "returned": len(page), "cursor": cursor,
                        "nextCursor": next_cursor if next_cursor < len(rows) else None},
            "scripts": page,
            "note": "Source text is never returned; hashes identify source versions but are not signatures."}


def audit_stage_security(stage_id: str, *, cursor: int = 0, limit: int = 100,
                         script_limit: int = MAX_SCRIPTS_DEFAULT,
                         time_budget_seconds: float = 20.0) -> dict:
    """Run bounded source-redacted security/release heuristics over staged scripts."""
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_NODES * 20:
        raise ValueError(f"cursor must be an integer between 0 and {MAX_NODES * 20}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if isinstance(script_limit, bool) or not isinstance(script_limit, int) or not 1 <= script_limit <= 200:
        raise ValueError("scriptLimit must be an integer between 1 and 200")
    if (isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)) or
            not 1 <= float(time_budget_seconds) <= 30):
        raise ValueError("timeBudgetSeconds must be between 1 and 30")

    stage = _read_stage(stage_id)
    scripts = []
    for service in sorted(stage["services"]):
        roots = _diff_child_entries(stage["services"][service].get("children") or [])
        stack = [(node, f"/{service}/{segment}") for _, node, segment in reversed(roots)]
        while stack:
            node, path = stack.pop()
            if node.get("className") in SCRIPT_CLASSES:
                scripts.append({"path": path, "className": node["className"], "source": node.get("source")})
            for _, child, segment in reversed(_diff_child_entries(node.get("children") or [])):
                stack.append((child, path + "/" + segment))

    finding_rows = []
    rule_counts = {rule[0]: 0 for rule in _SECURITY_RULES}
    started = time.monotonic()
    scanned_count = 0
    missing_sources = 0
    scanned_bytes = 0
    considered_count = 0
    truncated_reason = None
    for entry in scripts:
        if considered_count >= script_limit:
            truncated_reason = "script_limit"
            break
        if time.monotonic() - started >= float(time_budget_seconds):
            truncated_reason = "time_budget"
            break
        source = entry["source"]
        considered_count += 1
        if not isinstance(source, str):
            missing_sources += 1
            continue
        encoded = source.encode("utf-8")
        if scanned_bytes + len(encoded) > MAX_SECURITY_SOURCE_BYTES:
            considered_count -= 1
            truncated_reason = "source_byte_budget"
            break
        scanned_count += 1
        scanned_bytes += len(encoded)
        source_hash = hashlib.sha256(encoded).hexdigest()
        lines = source.splitlines()
        line_matches = {}
        for rule in _SECURITY_RULES:
            code, pattern = rule[0], rule[3]
            if pattern is None:
                continue
            for line_number, line in enumerate(lines, start=1):
                if pattern.search(line):
                    line_matches.setdefault(code, []).append(line_number)
        datastore_write = re.search(r"\b(?:SetAsync|UpdateAsync|IncrementAsync|RemoveAsync)\s*\(", source, re.I)
        has_error_boundary = bool(re.search(r"\b(?:pcall|xpcall)\s*\(", source, re.I))
        if datastore_write and not has_error_boundary:
            line_matches.setdefault("DATASTORE_WRITE_WITHOUT_PCALL", []).append(
                source.count("\n", 0, datastore_write.start()) + 1)
        infinite_loop = re.search(r"\bwhile\s+(?:true|1\s*==\s*1)\s+do\b", source, re.I)
        yields = bool(re.search(r"\b(?:task\.wait|coroutine\.yield|wait)\s*\(", source, re.I))
        if infinite_loop and not yields:
            line_matches.setdefault("UNBOUNDED_LOOP_NO_YIELD", []).append(
                source.count("\n", 0, infinite_loop.start()) + 1)
        for code, line_numbers in line_matches.items():
            rule = next(item for item in _SECURITY_RULES if item[0] == code)
            rule_counts[code] += len(line_numbers)
            for line_number in line_numbers:
                finding_rows.append({
                    "code": code, "title": rule[1], "severity": rule[2],
                    "path": entry["path"], "line": line_number,
                    "sourceSha256": source_hash, "message": rule[4],
                })
    if considered_count < len(scripts) and truncated_reason is None:
        truncated_reason = "budget"
    finding_rows.sort(key=lambda row: (row["path"], row["line"], row["code"]))
    total_findings = len(finding_rows)
    page = finding_rows[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    coverage_complete = considered_count == len(scripts) and missing_sources == 0
    rules = []
    for code, title, severity, _, rationale in _SECURITY_RULES:
        count = rule_counts[code]
        rules.append({"code": code, "title": title, "severity": severity,
                      "findingCount": count,
                      "status": "review" if count else "clear" if coverage_complete else "partial",
                      "guidance": rationale})
    high_findings = sum(1 for row in finding_rows if row["severity"] == "high")
    status = "blocked" if high_findings else "review" if total_findings else "clear"
    if not coverage_complete and not total_findings:
        status = "partial"
    return {"ok": True, "passed": high_findings == 0, "status": status,
            "stage": {"stageId": stage_id, "revision": stage.get("revision", 1),
                      "contentHash": content_hash(stage["services"])},
            "coverage": {"totalScripts": len(scripts), "consideredScripts": considered_count,
                         "scannedScripts": scanned_count, "missingSourceScripts": missing_sources,
                         "unscannedScripts": max(0, len(scripts) - considered_count),
                         "scannedSourceBytes": scanned_bytes, "complete": coverage_complete,
                         "truncatedReason": truncated_reason},
            "summary": {"rulesRun": len(_SECURITY_RULES), "totalFindings": total_findings,
                        "highFindings": high_findings, "returned": len(page),
                        "cursor": cursor, "nextCursor": next_cursor if next_cursor < total_findings else None},
            "rules": rules, "findings": page,
            "warnings": [
                "These 20 source-pattern checks are static heuristics, not a Luau parser, exploit proof, or runtime security review.",
                "Review each finding and test authorization, data validation, rate limits, and failure paths in a private Studio place.",
                "Script source and matched text are never returned; paths, line numbers and source hashes identify findings only.",
            ]}


def audit_stage_dependencies(stage_id: str, *, cursor: int = 0, limit: int = 100,
                             script_limit: int = MAX_SCRIPTS_DEFAULT,
                             time_budget_seconds: float = 20.0) -> dict:
    """Resolve simple staged `require` paths to ModuleScripts without returning source."""
    if isinstance(cursor, bool) or not isinstance(cursor, int) or not 0 <= cursor <= MAX_NODES * 20:
        raise ValueError(f"cursor must be an integer between 0 and {MAX_NODES * 20}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if isinstance(script_limit, bool) or not isinstance(script_limit, int) or not 1 <= script_limit <= 200:
        raise ValueError("scriptLimit must be an integer between 1 and 200")
    if (isinstance(time_budget_seconds, bool) or not isinstance(time_budget_seconds, (int, float)) or
            not 1 <= float(time_budget_seconds) <= 30):
        raise ValueError("timeBudgetSeconds must be between 1 and 30")

    stage = _read_stage(stage_id)
    instances = []
    scripts = []
    children_by_parent = {}
    by_path = {}
    for service_name in sorted(stage["services"]):
        service_root = "/" + service_name
        roots = _diff_child_entries(stage["services"][service_name].get("children") or [])
        stack = [(node, service_root + "/" + segment) for _, node, segment in reversed(roots)]
        while stack:
            node, path = stack.pop()
            entry = {"node": node, "path": path, "service": service_name}
            instances.append(entry)
            by_path[path] = entry
            parent = path.rsplit("/", 1)[0]
            children_by_parent.setdefault(parent, []).append(entry)
            if node.get("className") in SCRIPT_CLASSES:
                scripts.append(entry)
            for _, child, segment in reversed(_diff_child_entries(node.get("children") or [])):
                stack.append((child, path + "/" + segment))
    modules = [entry for entry in instances if entry["node"].get("className") == "ModuleScript"]

    require_pattern = re.compile(r"\brequire\s*\(", re.I)
    references = []
    scanned_scripts = 0
    missing_sources = 0
    considered_scripts = 0
    scanned_bytes = 0
    started = time.monotonic()
    truncated_reason = None
    reference_limit_reached = False

    def require_expressions(line: str):
        """Extract bounded same-line require arguments without evaluating Luau."""
        for match in require_pattern.finditer(line):
            start = match.end()
            depth = 1
            quote = None
            escaped = False
            expression = None
            end_limit = min(len(line), start + 2048)
            for position in range(start, end_limit):
                char = line[position]
                if quote is not None:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                    continue
                if char in ("'", '"'):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        raw = line[start:position].strip()
                        expression = raw if len(raw) <= 1024 else None
                        break
            yield expression, match.start() + 1

    def resolve_local_path(expression: str, caller_path: str):
        parts = expression.split(".")
        if not parts or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in parts):
            return "dynamic", None, None
        if parts[0] == "script":
            current = caller_path
            parts = parts[1:]
        elif parts[0] in SUPPORTED_SERVICES:
            current = "/" + parts[0]
            parts = parts[1:]
        else:
            return "dynamic", None, None
        for part in parts:
            if part == "Parent":
                parent = current.rsplit("/", 1)[0]
                if not parent or parent == current:
                    return "unresolved", None, None
                current = parent
                continue
            candidates = [entry for entry in children_by_parent.get(current, [])
                          if entry["node"].get("name") == part]
            if not candidates:
                return "unresolved", part, None
            if len(candidates) > 1:
                return "ambiguous", part, None
            current = candidates[0]["path"]
        target = by_path.get(current)
        if target is None:
            return "unresolved", parts[-1] if parts else None, None
        module_name = target["node"].get("name")
        if target["node"].get("className") != "ModuleScript":
            return "not_module", module_name, current
        return "resolved", module_name, current

    for entry in scripts:
        if considered_scripts >= script_limit:
            truncated_reason = "script_limit"
            break
        if time.monotonic() - started >= float(time_budget_seconds):
            truncated_reason = "time_budget"
            break
        source = entry["node"].get("source")
        considered_scripts += 1
        if not isinstance(source, str):
            missing_sources += 1
            continue
        encoded = source.encode("utf-8")
        if scanned_bytes + len(encoded) > MAX_SECURITY_SOURCE_BYTES:
            considered_scripts -= 1
            truncated_reason = "source_byte_budget"
            break
        scanned_scripts += 1
        scanned_bytes += len(encoded)
        for line_number, line in enumerate(source.splitlines(), start=1):
            for expression, column in require_expressions(line):
                if len(references) >= MAX_DEPENDENCY_REFERENCES:
                    reference_limit_reached = True
                    truncated_reason = "reference_limit"
                    break
                if expression is not None and re.fullmatch(r"[0-9]{1,20}", expression):
                    references.append({"status": "external", "callerPath": entry["path"],
                                       "line": line_number, "column": column,
                                       "externalAssetId": expression})
                    continue
                if expression is None:
                    status, module_name, target_path = "dynamic", None, None
                else:
                    status, module_name, target_path = resolve_local_path(expression, entry["path"])
                references.append({"status": status, "callerPath": entry["path"],
                                   "line": line_number, "column": column, "moduleName": module_name,
                                   "targetPath": target_path})
            if reference_limit_reached:
                break
        if reference_limit_reached:
            break
    references.sort(key=lambda row: (row["callerPath"], row["line"], row["column"], row["status"]))
    total = len(references)
    page = references[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    counts = {status: sum(1 for row in references if row["status"] == status)
              for status in ("resolved", "ambiguous", "unresolved", "not_module", "external", "dynamic")}
    if considered_scripts < len(scripts) and truncated_reason is None:
        truncated_reason = "budget"
    return {"ok": True, "stage": {"stageId": stage_id,
                                    "revision": stage.get("revision", 1),
                                    "contentHash": content_hash(stage["services"])},
            "coverage": {"scriptsFound": len(scripts), "scriptsConsidered": considered_scripts,
                         "scriptsScanned": scanned_scripts, "missingSourceScripts": missing_sources,
                         "unscannedScripts": max(0, len(scripts) - considered_scripts),
                         "scannedSourceBytes": scanned_bytes,
                         "complete": considered_scripts == len(scripts) and missing_sources == 0 and truncated_reason is None,
                         "truncatedReason": truncated_reason},
            "summary": {"moduleScripts": len(modules), "totalRequires": total,
                        **counts, "returned": len(page), "cursor": cursor,
                        "nextCursor": next_cursor if next_cursor < total else None},
            "references": page,
            "note": "Only simple same-line `script.Parent.*` or direct service-root paths are resolved; dynamic expressions are labeled, never executed. Comments and strings can cause false positives, while multiline calls may be missed. Script source is never returned."}


def audit_staged_assets(stage_id: str, *, limit: int = 50) -> dict:
    """Run the existing offline kit-reference audit across every staged service."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    stage = _read_stage(stage_id)
    service_roots = [
        {"name": service, "className": service,
         "properties": copy.deepcopy(payload.get("properties") or {}),
         "children": copy.deepcopy(payload.get("children") or [])}
        for service, payload in sorted(stage["services"].items())
    ]
    from asset_reference_audit import audit_asset_reference_report
    report = audit_asset_reference_report(tree=service_roots, limit=limit)
    report.pop("kitRoot", None)
    report["stage"] = {"stageId": stage_id, "revision": stage.get("revision", 1),
                       "contentHash": content_hash(stage["services"])}
    report["scanned"]["instances"] = sum(1 for _ in _walk_nodes(stage["services"]))
    report["scanned"]["scripts"] = sum(
        1 for node, _ in _walk_nodes(stage["services"]) if node.get("className") in SCRIPT_CLASSES)
    report["offline"] = True
    report["warnings"] = [
        "This scans staged JSON and the local kit manifest only; it makes no Studio or network request.",
        "Cloud rbxassetid references are informational unless the kit manifest tracks cloud IDs.",
    ]
    return report


def _diff_hash(value: Any, present: bool = True) -> str:
    wrapped = {"present": bool(present), "value": value if present else None}
    return hashlib.sha256(_canonical_json(wrapped)).hexdigest()


def _diff_preview(value: Any) -> Any:
    raw = _canonical_json(value)
    if len(raw) <= 512:
        return json.loads(raw.decode("utf-8"))
    return {"omitted": True, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _diff_child_entries(children: list) -> list:
    occurrences = {}
    entries = []
    for node in children:
        name = node["name"]
        occurrence = occurrences.get(name, 0) + 1
        occurrences[name] = occurrence
        # JSON-Pointer escaping keeps unusual but valid instance names unambiguous.
        segment = name.replace("~", "~0").replace("/", "~1") + f"[{occurrence}]"
        entries.append(((name, occurrence), node, segment))
    return entries


def _diff_subtree_size(node: dict) -> int:
    total = 0
    stack = [node]
    while stack:
        current = stack.pop()
        total += 1
        stack.extend(current.get("children") or [])
    return total


def diff_stages(base_stage_id: str, stage_id: str, *, limit: int = 100,
                include_values: bool = False) -> dict:
    """Compare two persistent drafts without emitting source or modifying staged content.

    Paths are JSON-Pointer-like and same-named siblings receive a one-based
    occurrence suffix. `include_values` exposes only small property/attribute
    values; script source is always represented by hashes, never returned.
    """
    if not isinstance(base_stage_id, str) or not _STAGE_ID_RE.fullmatch(base_stage_id):
        raise ValueError("baseStageId must contain only letters, numbers, underscores or hyphens")
    if not isinstance(stage_id, str) or not _STAGE_ID_RE.fullmatch(stage_id):
        raise ValueError("stageId must contain only letters, numbers, underscores or hyphens")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if not isinstance(include_values, bool):
        raise ValueError("includeValues must be a boolean")

    # Keep both reads in one in-process critical section so a concurrent update
    # cannot make a single comparison combine two different stage revisions.
    with _LOCK:
        base = _read_stage_locked(base_stage_id)
        target = _read_stage_locked(stage_id)

    changes = []
    counts = {"added": 0, "removed": 0, "modified": 0,
              "addedInstances": 0, "removedInstances": 0}
    max_fields_per_change = 25

    def append_change(change: str, path: str, class_name: str, fields: list = None,
                      subtree_nodes: int = None):
        counts[change] += 1
        record = {"change": change, "path": path, "className": class_name}
        if subtree_nodes is not None:
            key = "addedInstances" if change == "added" else "removedInstances"
            counts[key] += subtree_nodes
            record["subtreeNodeCount"] = subtree_nodes
        if fields is not None:
            record["changedFieldCount"] = len(fields)
            record["fieldChanges"] = fields[:max_fields_per_change]
            record["fieldsChanged"] = [entry["field"] for entry in fields[:max_fields_per_change]]
            if len(fields) > max_fields_per_change:
                record["fieldsTruncated"] = True
        if len(changes) < limit:
            changes.append(record)

    def map_field_changes(prefix: str, before: dict, after: dict) -> list:
        fields = []
        keys = sorted(set(before) | set(after), key=lambda item: str(item))
        for key in keys:
            before_present = key in before
            after_present = key in after
            old_value = before.get(key)
            new_value = after.get(key)
            if before_present == after_present and _canonical_json(old_value) == _canonical_json(new_value):
                continue
            key_text = str(key)
            if len(key_text) > 160:
                key_text = key_text[:157] + "..."
            field = f"{prefix}[{json.dumps(key_text, ensure_ascii=False)}]"
            entry = {
                "field": field,
                "beforeSha256": _diff_hash(old_value, before_present) if before_present else None,
                "afterSha256": _diff_hash(new_value, after_present) if after_present else None,
                "beforePresent": before_present,
                "afterPresent": after_present,
            }
            if include_values:
                if before_present:
                    entry["beforeValue"] = _diff_preview(old_value)
                if after_present:
                    entry["afterValue"] = _diff_preview(new_value)
            fields.append(entry)
        return fields

    def compare_children(parent_path: str, before_children: list, after_children: list) -> bool:
        old_entries = _diff_child_entries(before_children)
        new_entries = _diff_child_entries(after_children)
        old_by_key = {key: (node, segment) for key, node, segment in old_entries}
        new_by_key = {key: (node, segment) for key, node, segment in new_entries}
        common = set(old_by_key) & set(new_by_key)
        old_common_order = [key for key, _, _ in old_entries if key in common]
        new_common_order = [key for key, _, _ in new_entries if key in common]
        reordered = old_common_order != new_common_order

        for key, (node, segment) in old_by_key.items():
            if key not in new_by_key:
                append_change("removed", parent_path + "/" + segment,
                              str(node.get("className") or "Instance"),
                              subtree_nodes=_diff_subtree_size(node))
        for key, (node, segment) in new_by_key.items():
            if key not in old_by_key:
                append_change("added", parent_path + "/" + segment,
                              str(node.get("className") or "Instance"),
                              subtree_nodes=_diff_subtree_size(node))
        for key in sorted(common):
            old_node, old_segment = old_by_key[key]
            new_node, _ = new_by_key[key]
            compare_node(parent_path + "/" + old_segment, old_node, new_node)
        return reordered

    def compare_node(path: str, before: dict, after: dict):
        fields = []
        if before.get("className") != after.get("className"):
            fields.append({"field": "className",
                           "beforeSha256": _diff_hash(before.get("className")),
                           "afterSha256": _diff_hash(after.get("className"))})
        fields.extend(map_field_changes("properties", before.get("properties") or {},
                                        after.get("properties") or {}))
        fields.extend(map_field_changes("attributes", before.get("attributes") or {},
                                        after.get("attributes") or {}))
        if before.get("tags", []) != after.get("tags", []):
            fields.append({"field": "tags",
                           "beforeSha256": _diff_hash(before.get("tags", [])),
                           "afterSha256": _diff_hash(after.get("tags", []))})
        old_source_present = "source" in before
        new_source_present = "source" in after
        if (old_source_present != new_source_present or
                before.get("source") != after.get("source")):
            fields.append({"field": "source",
                           "beforeSha256": _diff_hash(before.get("source"), old_source_present) if old_source_present else None,
                           "afterSha256": _diff_hash(after.get("source"), new_source_present) if new_source_present else None,
                           "sourceContentReturned": False})
        reordered = compare_children(path, before.get("children") or [], after.get("children") or [])
        if reordered:
            old_order = [key for key, _, _ in _diff_child_entries(before.get("children") or [])]
            new_order = [key for key, _, _ in _diff_child_entries(after.get("children") or [])]
            fields.append({"field": "children.order",
                           "beforeSha256": _diff_hash(old_order),
                           "afterSha256": _diff_hash(new_order)})
        if fields:
            append_change("modified", path, str(after.get("className") or "Instance"), fields)

    for service in sorted(set(base["services"]) | set(target["services"])):
        base_service = base["services"].get(service)
        target_service = target["services"].get(service)
        service_path = "/" + service.replace("~", "~0").replace("/", "~1")
        if base_service is None:
            count = sum(_diff_subtree_size(node) for node in target_service.get("children", []))
            append_change("added", service_path, service, subtree_nodes=count)
            continue
        if target_service is None:
            count = sum(_diff_subtree_size(node) for node in base_service.get("children", []))
            append_change("removed", service_path, service, subtree_nodes=count)
            continue
        fields = map_field_changes("properties", base_service.get("properties") or {},
                                   target_service.get("properties") or {})
        if compare_children(service_path, base_service.get("children") or [],
                            target_service.get("children") or []):
            old_order = [key for key, _, _ in _diff_child_entries(base_service.get("children") or [])]
            new_order = [key for key, _, _ in _diff_child_entries(target_service.get("children") or [])]
            fields.append({"field": "children.order",
                           "beforeSha256": _diff_hash(old_order),
                           "afterSha256": _diff_hash(new_order)})
        if fields:
            append_change("modified", service_path, service, fields)

    total = counts["added"] + counts["removed"] + counts["modified"]
    return {
        "ok": True,
        "base": {"stageId": base_stage_id, "name": base["name"],
                 "revision": base.get("revision", 1), "contentHash": content_hash(base["services"])},
        "target": {"stageId": stage_id, "name": target["name"],
                   "revision": target.get("revision", 1), "contentHash": content_hash(target["services"])},
        "summary": {**counts, "totalChanges": total, "returned": len(changes),
                    "truncated": total > len(changes), "limit": limit},
        "changes": changes,
        "includeValues": include_values,
        "warnings": [
            "This compares staged JSON structure only; it does not compare live Studio state or runtime behavior.",
            "Nodes are matched by name and one-based same-name sibling occurrence; without authored IDs, reordering duplicate names can appear as field edits.",
            "Reading a stage externally modified on disk may run the existing integrity repair, refreshing its content hash and invalidating stale simulation/export receipts.",
            "Script source is never returned. includeValues=true may expose small property or attribute values from the drafts.",
        ],
    }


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
