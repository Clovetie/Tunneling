"""Bounded native Roblox animation clips and typed property-track authoring.

The module has no Studio dependency: callers can validate and generate Luau on
the bridge host.  Studio installation/preview is handled by mcp_core.py.

Native clip types
-----------------
``keyframe_sequence`` generates Keyframe/KeyframeSequence/Pose instances.
``curve_animation`` generates hierarchical CurveAnimation, Vector3Curve,
EulerRotationCurve/RotationCurve and FloatCurve instances.  ``property_tracks``
generates a runtime ModuleScript for typed properties; it is deliberately not
represented as a native Animation asset.

The input format is JSON-safe.  Rig rotations are degrees unless a 12-component
CFrame is supplied.  CFrame components are x,y,z followed by the 3x3 rotation
matrix, matching CFrame:GetComponents().  All names and paths are validated
before they are embedded in generated Luau.
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

from animation_compat import (
    animora_to_args,
    compatibility_metadata,
    eclipse_to_args,
    normalize_source_name,
    ui_animation_to_args,
)


MAX_TRACKS = 32
MAX_KEYFRAMES_PER_TRACK = 96
MAX_TOTAL_KEYFRAMES = 384
MAX_DURATION_SECONDS = 120.0
MAX_POSITION = 10000.0
MAX_ROTATION_DEGREES = 3600.0
MAX_PROPERTY_VALUE = 1000000.0
VALID_PRIORITIES = ("Core", "Idle", "Movement", "Action", "Action2", "Action3", "Action4")
VALID_ROTATION_ORDERS = ("XYZ", "XZY", "YZX", "YXZ", "ZXY", "ZYX")
VALID_INTERPOLATION = {"constant": "Constant", "linear": "Linear", "cubic": "Cubic"}
POSE_EASING = ("Linear", "Constant", "Cubic", "CubicV2", "Elastic", "Bounce")
POSE_DIRECTIONS = ("In", "Out", "InOut")
PROPERTY_TYPES = {"number", "boolean", "vector2", "vector3", "color3", "udim2", "cframe"}
PROPERTY_CHANNELS = {
    "number": 1, "boolean": 1, "vector2": 2, "vector3": 3,
    "color3": 3, "udim2": 4, "cframe": 12,
}

DEFAULT_TRACKS = [{
    "joint": "HumanoidRootPart",
    "keyframes": [
        {"time": 0, "position": [0, 0, 0], "rotation": [0, 0, 0]},
        {"time": 1, "position": [0, 0.12, 0], "rotation": [0, 0, 0], "interpolation": "linear"},
        {"time": 2, "position": [0, 0, 0], "rotation": [0, 0, 0]},
    ],
}]
WAVE_TRACKS = [{
    "joint": "RightUpperArm",
    "parent": "UpperTorso",
    "keyframes": [
        {"time": 0, "rotation": [0, 0, 15]},
        {"time": 0.5, "rotation": [0, 0, 120]},
        {"time": 1, "rotation": [0, 0, 15]},
    ],
}]

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_ -]{0,63}$")
_PROPERTY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MODULE_RE = re.compile(r"[^A-Za-z0-9_]")


def _number(value: Any, label: str, low: float = -MAX_PROPERTY_VALUE, high: float = MAX_PROPERTY_VALUE) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or result < low or result > high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}")
    return round(result, 8)


def _vector(value: Any, length: int, label: str, limit: float = MAX_PROPERTY_VALUE) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != length:
        raise ValueError(f"{label} must be an array of {length} numbers")
    return [_number(item, f"{label}[{index}]", -limit, limit) for index, item in enumerate(value)]


def _safe_name(value: Any, fallback: str = "Clip") -> str:
    raw = str(value or fallback).strip()
    clean = _MODULE_RE.sub("_", raw)[:48].strip("_")
    if not clean:
        clean = fallback
    if not clean[0].isalpha():
        clean = "Clip_" + clean
    return clean


def _canonical(value: Any, choices: tuple[str, ...], fallback: str, label: str) -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    for choice in choices:
        if text.lower() == choice.lower():
            return choice
    raise ValueError(f"{label} must be one of: {', '.join(choices)}")


def _interpolation(value: Any, fallback: str = "Linear") -> str:
    if value is None:
        return fallback
    text = str(value).strip().lower()
    if text not in VALID_INTERPOLATION:
        raise ValueError("interpolation must be Constant, Linear, or Cubic")
    return VALID_INTERPOLATION[text]


def _check_unknown(raw: dict, allowed: set[str], label: str) -> None:
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{label} has unknown field(s): {', '.join(sorted(unknown))}")


def _safe_joint(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} needs a name")
    result = value.strip()
    if not _NAME_RE.fullmatch(result):
        raise ValueError(f"{label} must use letters, numbers, spaces, underscores or hyphens")
    return result


def _safe_target(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} needs a dot path from game")
    result = value.strip()
    if len(result) > 512 or any(not _NAME_RE.fullmatch(part) for part in result.split(".")):
        raise ValueError(f"{label} must be a dot path of valid instance names")
    return result


def _property_value(value: Any, kind: str, label: str) -> list[float]:
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{label} must be true or false")
        return [1.0 if value else 0.0]
    if kind == "number":
        return [_number(value, label)]
    if kind == "udim2":
        if isinstance(value, (list, tuple)):
            return _vector(value, 4, label)
        if not isinstance(value, dict):
            raise ValueError(f"{label} must be [xScale,xOffset,yScale,yOffset] or a UDim2 object")
        def component(axis: str) -> list[float]:
            raw = value.get(axis, value.get(axis.upper()))
            if not isinstance(raw, dict):
                raise ValueError(f"{label}.{axis} must contain scale and offset")
            return [
                _number(raw.get("scale", raw.get("Scale")), f"{label}.{axis}.scale"),
                _number(raw.get("offset", raw.get("Offset")), f"{label}.{axis}.offset"),
            ]
        return component("x") + component("y")
    lengths = {"vector2": 2, "vector3": 3, "color3": 3, "cframe": 12}
    if kind not in lengths:
        raise ValueError(f"unsupported property type {kind!r}")
    return _vector(value, lengths[kind], label)


def _tangent_value(value: Any, kind: str, label: str) -> float | list[float]:
    if kind == "scalar":
        # RotationCurveKey uses one scalar tangent, not three axis tangents.
        if isinstance(value, (list, tuple)) and len(value) == 1:
            value = value[0]
        return _number(value, label, -MAX_PROPERTY_VALUE, MAX_PROPERTY_VALUE)
    return _vector(value, 3, label, MAX_PROPERTY_VALUE)


def _normalize_rig_key(raw: Any, label: str, lossy: bool, warnings: list[str],
                       tangent_kind: str = "vector") -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    _check_unknown(raw, {
        "time", "position", "rotation", "cframe", "interpolation", "easingStyle",
        "easingDirection", "leftTangent", "rightTangent",
    }, label)
    at = _number(raw.get("time"), f"{label}.time", 0.0, MAX_DURATION_SECONDS)
    raw_cframe = raw.get("cframe")
    raw_position = raw.get("position")
    raw_rotation = raw.get("rotation")
    cframe = None
    if raw_cframe is not None:
        if raw_position is not None or raw_rotation is not None:
            raise ValueError(f"{label} cannot combine cframe with position/rotation")
        cframe = _vector(raw_cframe, 12, f"{label}.cframe")
        position = cframe[:3]
        rotation = [0.0, 0.0, 0.0]
        position_specified = True
        rotation_specified = True
    else:
        position = _vector(raw_position if raw_position is not None else [0, 0, 0], 3,
                           f"{label}.position", MAX_POSITION)
        rotation = _vector(raw_rotation if raw_rotation is not None else [0, 0, 0], 3,
                           f"{label}.rotation", MAX_ROTATION_DEGREES)
        position_specified = raw_position is not None
        rotation_specified = raw_rotation is not None
        if not position_specified and not rotation_specified:
            position_specified = rotation_specified = True

    style = None
    direction = None
    if raw.get("easingStyle") is not None:
        requested_style = str(raw["easingStyle"]).strip()
        style = next((choice for choice in POSE_EASING if requested_style.lower() == choice.lower()), None)
        if style is None:
            if not lossy:
                raise ValueError(f"{label}.easingStyle must be one of: {', '.join(POSE_EASING)}")
            warnings.append(f"{label}: easing {requested_style!r} was approximated with Linear")
            style = "Linear"
    if raw.get("easingDirection") is not None:
        direction = _canonical(raw["easingDirection"], POSE_DIRECTIONS, "InOut", f"{label}.easingDirection")
    if raw.get("interpolation") is not None:
        mode = _interpolation(raw["interpolation"])
    elif style is not None:
        mode = {
            "Constant": "Constant", "Linear": "Linear", "Cubic": "Cubic",
            "CubicV2": "Cubic", "Elastic": "Cubic", "Bounce": "Cubic",
        }.get(style, "Linear")
        if style in {"Elastic", "Bounce"} and lossy:
            warnings.append(f"{label}: {style} easing was approximated with Cubic curves")
    else:
        mode = "Linear"
    if style is None:
        style = {"Constant": "Constant", "Linear": "Linear", "Cubic": "CubicV2"}[mode]
    if direction is None:
        direction = "InOut"

    left = raw.get("leftTangent")
    right = raw.get("rightTangent")
    left_tangent = _tangent_value(left, tangent_kind, f"{label}.leftTangent") if left is not None else None
    right_tangent = _tangent_value(right, tangent_kind, f"{label}.rightTangent") if right is not None else None
    if right_tangent is not None and mode != "Cubic":
        raise ValueError(f"{label}.rightTangent requires Cubic interpolation")
    result = {
        "time": at, "position": position, "rotation": rotation,
        "interpolation": mode, "easingStyle": style, "easingDirection": direction,
        "positionSpecified": position_specified, "rotationSpecified": rotation_specified,
    }
    if cframe is not None:
        result["cframe"] = cframe
    if left_tangent is not None:
        result["leftTangent"] = left_tangent
    if right_tangent is not None:
        result["rightTangent"] = right_tangent
    return result


def _normalize_rig_tracks(raw_tracks: Any, parents: dict | None, default_encoding: str,
                          lossy: bool, warnings: list[str]) -> list[dict]:
    if not isinstance(raw_tracks, list) or not raw_tracks:
        raise ValueError("rig tracks must be a non-empty array")
    if len(raw_tracks) > MAX_TRACKS:
        raise ValueError(f"at most {MAX_TRACKS} rig tracks are allowed")
    if parents is not None and not isinstance(parents, dict):
        raise ValueError("parents must be a joint-to-parent object")
    parent_map = {str(k): str(v) for k, v in (parents or {}).items()}
    result = []
    seen = set()
    total = 0
    for index, raw in enumerate(raw_tracks, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"track #{index} must be an object")
        _check_unknown(raw, {"joint", "parent", "keyframes", "rotationEncoding"}, f"track #{index}")
        joint = _safe_joint(raw.get("joint"), f"track #{index}.joint")
        if joint in seen:
            raise ValueError(f"joint {joint!r} appears more than once")
        seen.add(joint)
        parent = raw.get("parent", parent_map.get(joint))
        if parent is not None:
            parent = _safe_joint(parent, f"track {joint}.parent")
            if parent == joint:
                raise ValueError(f"joint {joint!r} cannot be its own parent")
        raw_keys = raw.get("keyframes")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise ValueError(f"track {joint!r} needs keyframes")
        if len(raw_keys) > MAX_KEYFRAMES_PER_TRACK:
            raise ValueError(f"track {joint!r} has too many keyframes")
        total += len(raw_keys)
        if total > MAX_TOTAL_KEYFRAMES:
            raise ValueError(f"at most {MAX_TOTAL_KEYFRAMES} keyframes are allowed")
        encoding = _canonical(raw.get("rotationEncoding", default_encoding), ("euler", "cframe"),
                              "euler", f"track {joint}.rotationEncoding").lower()
        if any(isinstance(raw_key, dict) and raw_key.get("cframe") is not None for raw_key in raw_keys):
            encoding = "cframe"
        tangent_kind = "scalar" if encoding == "cframe" else "vector"
        keys = []
        previous = -1.0
        for key_index, raw_key in enumerate(raw_keys, 1):
            key = _normalize_rig_key(raw_key, f"track {joint} keyframe {key_index}", lossy, warnings,
                                     tangent_kind=tangent_kind)
            if key["time"] <= previous:
                raise ValueError(f"keyframe times for {joint!r} must be strictly increasing")
            previous = key["time"]
            keys.append(key)
        if any(key["positionSpecified"] != keys[0]["positionSpecified"] for key in keys):
            warnings.append(f"track {joint!r} has inconsistent Position channels; missing values default to zero")
        if any(key["rotationSpecified"] != keys[0]["rotationSpecified"] for key in keys):
            warnings.append(f"track {joint!r} has inconsistent Rotation channels; missing values default to zero")
        result.append({
            "joint": joint, "parent": parent, "keyframes": keys,
            "rotationEncoding": encoding,
            "positionSpecified": any(key["positionSpecified"] for key in keys),
            "rotationSpecified": any(key["rotationSpecified"] for key in keys),
        })
    return result


def _normalize_property_tracks(raw_tracks: Any, lossy: bool, warnings: list[str]) -> list[dict]:
    if not isinstance(raw_tracks, list) or not raw_tracks:
        raise ValueError("property tracks must be a non-empty array")
    if len(raw_tracks) > MAX_TRACKS:
        raise ValueError(f"at most {MAX_TRACKS} property tracks are allowed")
    result = []
    seen = set()
    total = 0
    for index, raw in enumerate(raw_tracks, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"property track #{index} must be an object")
        _check_unknown(raw, {"target", "property", "type", "keyframes"}, f"property track #{index}")
        target = _safe_target(raw.get("target"), f"property track #{index}.target")
        prop = raw.get("property")
        if not isinstance(prop, str) or not _PROPERTY_RE.fullmatch(prop.strip()):
            raise ValueError(f"property track #{index}.property must be a valid property identifier")
        prop = prop.strip()
        identity = target + "." + prop
        if identity in seen:
            raise ValueError(f"property track {identity!r} appears more than once")
        seen.add(identity)
        kind = str(raw.get("type", "number")).strip().lower()
        if kind not in PROPERTY_TYPES:
            raise ValueError(f"property track {identity!r} has unsupported type {kind!r}")
        raw_keys = raw.get("keyframes")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise ValueError(f"property track {identity!r} needs keyframes")
        if len(raw_keys) > MAX_KEYFRAMES_PER_TRACK:
            raise ValueError(f"property track {identity!r} has too many keyframes")
        total += len(raw_keys)
        if total > MAX_TOTAL_KEYFRAMES:
            raise ValueError(f"at most {MAX_TOTAL_KEYFRAMES} keyframes are allowed")
        keys = []
        previous = -1.0
        channels = PROPERTY_CHANNELS[kind]
        for key_index, raw_key in enumerate(raw_keys, 1):
            label = f"property track {identity} keyframe {key_index}"
            if not isinstance(raw_key, dict):
                raise ValueError(f"{label} must be an object")
            _check_unknown(raw_key, {"time", "value", "interpolation", "leftTangent", "rightTangent"}, label)
            at = _number(raw_key.get("time"), f"{label}.time", 0.0, MAX_DURATION_SECONDS)
            if at <= previous:
                raise ValueError(f"keyframe times for {identity!r} must be strictly increasing")
            previous = at
            if "value" not in raw_key:
                raise ValueError(f"{label} needs value")
            raw_value = raw_key["value"]
            # Compatibility adapters emit channel arrays; native callers may
            # use scalar number/boolean values. Accept both at this boundary.
            if kind in {"number", "boolean"} and isinstance(raw_value, (list, tuple)) and len(raw_value) == 1:
                raw_value = raw_value[0]
                if kind == "boolean" and isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
                    if raw_value not in (0, 1):
                        raise ValueError(f"{label}.value boolean channel must be 0 or 1")
                    raw_value = bool(raw_value)
            values = _property_value(raw_value, kind, f"{label}.value")
            mode = _interpolation(raw_key.get("interpolation"), "Constant" if kind in {"boolean", "cframe"} else "Linear")
            if kind == "cframe" and mode != "Constant":
                warnings.append(
                    f"{label}: CFrame property tracks interpolate matrix components independently; "
                    "use Constant or densely sampled keys for exact transform interpolation"
                )
            if kind == "boolean" and mode != "Constant":
                if not lossy:
                    raise ValueError(f"{label}: boolean values require Constant interpolation")
                warnings.append(f"{label}: boolean interpolation was changed to Constant")
                mode = "Constant"
            left = raw_key.get("leftTangent")
            right = raw_key.get("rightTangent")
            left_tangent = None
            right_tangent = None
            if left is not None:
                left_tangent = ([_number(left, f"{label}.leftTangent")] if channels == 1
                                else _vector(left, channels, f"{label}.leftTangent"))
            if right is not None:
                right_tangent = ([_number(right, f"{label}.rightTangent")] if channels == 1
                                 else _vector(right, channels, f"{label}.rightTangent"))
            if right_tangent is not None and mode != "Cubic":
                raise ValueError(f"{label}.rightTangent requires Cubic interpolation")
            key = {"time": at, "values": values, "interpolation": mode}
            if left_tangent is not None:
                key["leftTangent"] = left_tangent
            if right_tangent is not None:
                key["rightTangent"] = right_tangent
            keys.append(key)
        result.append({
            "target": target, "property": prop, "type": kind,
            "channels": channels, "keyframes": keys,
        })
    return result


def _hierarchy(tracks: list[dict], root: str | None, warnings: list[str]) -> list[dict]:
    nodes: dict[str, dict] = {}
    for track in tracks:
        nodes[track["joint"]] = {"name": track["joint"], "parent": track.get("parent"), "track": track}
    def ensure(name: str) -> None:
        if name not in nodes:
            nodes[name] = {"name": name, "parent": None, "track": None}
            warnings.append(f"Hierarchy contains placeholder {name!r}; verify it against the target rig")
    for track in tracks:
        if track.get("parent"):
            ensure(track["parent"])
    if root:
        root = _safe_joint(root, "root")
        ensure(root)
        for node in nodes.values():
            if node["name"] != root and node.get("parent") is None:
                node["parent"] = root
    # Detect cycles before generating recursive Luau helpers.
    visiting = set()
    visited = set()
    def visit(name: str) -> None:
        if name in visiting:
            raise ValueError(f"animation hierarchy contains a cycle at {name!r}")
        if name in visited:
            return
        visiting.add(name)
        parent = nodes[name].get("parent")
        if parent:
            ensure(parent)
            visit(parent)
        visiting.remove(name)
        visited.add(name)
    for name in list(nodes):
        visit(name)
    def depth(name: str) -> int:
        level = 0
        current = nodes[name]
        while current.get("parent"):
            level += 1
            current = nodes[current["parent"]]
        return level
    return sorted(nodes.values(), key=lambda node: (depth(node["name"]), node["name"]))


def _curve_key(key: dict, channel: str, include_cframe: bool = False) -> dict:
    result = {
        "time": key["time"], "values": key[channel],
        "interpolation": key["interpolation"],
    }
    if include_cframe:
        if key.get("cframe") is not None:
            result["cframe"] = key["cframe"]
        else:
            result["position"] = key["position"]
            result["rotation"] = key["rotation"]
    for tangent in ("leftTangent", "rightTangent"):
        if key.get(tangent) is not None:
            result[tangent] = key[tangent]
    return result


def _prepare_native(native: dict, root: str | None, warnings: list[str]) -> None:
    tracks = native["tracks"]
    nodes = _hierarchy(tracks, root, warnings)
    native["folders"] = [{"name": node["name"], "parent": node.get("parent")} for node in nodes]
    if native["clipType"] == "curve_animation":
        curve_tracks = []
        for track in tracks:
            position_keys = [_curve_key(key, "position") for key in track["keyframes"]]
            rotation_keys = [
                _curve_key(key, "rotation", include_cframe=track["rotationEncoding"] == "cframe")
                for key in track["keyframes"]
            ]
            curve_tracks.append({
                "joint": track["joint"],
                "rotationEncoding": track["rotationEncoding"],
                "positionKeys": position_keys if track["positionSpecified"] else [],
                "rotationKeys": rotation_keys if track["rotationSpecified"] else [],
            })
        native["data"] = {
            "clipType": "curve_animation", "folders": native["folders"], "tracks": curve_tracks,
        }
        return

    # PoseEasingStyle.Cubic is a deprecated alias with a direction-reversal
    # bug.  CurveAnimation uses KeyInterpolationMode.Cubic instead and does not
    # emit a Pose enum, so only canonicalize the KeyframeSequence representation.
    for track in tracks:
        for key in track["keyframes"]:
            if key["easingStyle"] == "Cubic":
                key["easingStyle"] = "CubicV2"
                warnings.append(f"track {track['joint']!r}: deprecated Pose Cubic easing was canonicalized to CubicV2")

    # KeyframeSequence has one global Keyframe per distinct time.  Include the
    # ancestor chain with Weight=0 for unkeyed ancestors, following the reviewed
    # Animora hierarchy pattern without copying its plugin code.
    by_time: dict[float, dict[str, dict]] = {}
    for track in tracks:
        for key in track["keyframes"]:
            by_time.setdefault(key["time"], {})[track["joint"]] = key
    keyframes = []
    nodes_by_name = {node["name"]: node for node in nodes}
    for at in sorted(by_time):
        keyed = by_time[at]
        poses: dict[str, dict] = {}
        def add_pose(name: str, poses: dict = poses, keyed: dict = keyed) -> None:
            if name in poses:
                return
            node = nodes_by_name[name]
            parent = node.get("parent")
            if parent:
                add_pose(parent)
            key = keyed.get(name)
            pose = {
                "name": name,
                "parent": parent if parent in poses else None,
                "weight": 1 if key else 0,
                "position": key["position"] if key else [0.0, 0.0, 0.0],
                "rotation": key["rotation"] if key else [0.0, 0.0, 0.0],
                "easingStyle": key["easingStyle"] if key else "Linear",
                "easingDirection": key["easingDirection"] if key else "InOut",
            }
            if key and key.get("cframe") is not None:
                pose["cframe"] = key["cframe"]
            poses[name] = pose
        for joint in keyed:
            add_pose(joint)
        keyframes.append({"time": at, "poses": list(poses.values())})
        # Keep the exact normalized time as the grouping key; rounding two
        # distinct input times could silently overwrite one track's pose.
    native["data"] = {"clipType": "keyframe_sequence", "keyframes": keyframes}
    native["generatedKeyframeCount"] = len(keyframes)


def _duration(tracks: list[dict]) -> float:
    return max((key["time"] for track in tracks for key in track["keyframes"]), default=0.0)


def _normalize(args: dict) -> dict:
    if not isinstance(args, dict):
        raise ValueError("animation arguments must be an object")
    for flag in ("installInStudio", "previewInStudio"):
        if flag in args and not isinstance(args[flag], bool):
            raise ValueError(f"{flag} must be a boolean")
    source = normalize_source_name(args.get("source", "native"))
    warnings: list[str] = []
    compatibility: dict = {}
    imported: dict = {}
    if source == "animora":
        if not isinstance(args.get("project"), dict):
            raise ValueError("source='animora' requires a project object")
        imported = animora_to_args(args["project"], args.get("parents"))
        warnings.extend(imported.get("warnings") or [])
        compatibility = imported.get("compatibility") or compatibility_metadata(source)
    elif source == "ui_animator":
        if not isinstance(args.get("project"), dict):
            raise ValueError("source='ui_animator' requires an extracted project object")
        imported = ui_animation_to_args(args["project"])
        warnings.extend(imported.get("warnings") or [])
        compatibility = imported.get("compatibility") or compatibility_metadata(source)
    elif source == "eclipse_mcp":
        if not isinstance(args.get("project"), dict):
            raise ValueError("source='eclipse_mcp' requires an extracted project object")
        imported = eclipse_to_args(args["project"], args.get("parents"))
        warnings.extend(imported.get("warnings") or [])
        compatibility = imported.get("compatibility") or compatibility_metadata(source)
    elif source == "myanimator":
        raise ValueError(
            "MyAnimator is reference-only in this integration: its reviewed snapshot "
            "has no safe JSON export contract and does not include the referenced Animator.lua. "
            "Use native KeyframeSequence tracks or a reviewed Animora JSON export instead."
        )

    if imported:
        raw_native = imported.get("tracks") or []
        raw_property = imported.get("propertyTracks") or []
        requested_type = args.get("clipType")
        valid_types = {"keyframe_sequence", "curve_animation", "property_tracks", "combined"}
        if requested_type is not None and requested_type not in valid_types:
            raise ValueError("clipType must be keyframe_sequence, curve_animation, property_tracks, or combined")
        native_type = args.get("nativeClipType", "keyframe_sequence")
        if native_type not in {"keyframe_sequence", "curve_animation"}:
            raise ValueError("nativeClipType must be keyframe_sequence or curve_animation")
        if requested_type in ("keyframe_sequence", "curve_animation"):
            native_type = requested_type
        has_native = bool(raw_native)
        has_property = bool(raw_property)
        if requested_type == "combined" and not (has_native and has_property):
            raise ValueError("clipType='combined' requires both rig tracks and propertyTracks")
        if requested_type == "property_tracks" and has_native:
            raise ValueError("clipType='property_tracks' cannot import rig tracks; use 'combined'")
        if requested_type in ("keyframe_sequence", "curve_animation") and not has_native:
            raise ValueError(f"clipType={requested_type!r} requires rig tracks")
        if has_native and has_property:
            if requested_type not in (None, "combined"):
                raise ValueError("a combined compatibility project requires clipType='combined'")
            clip_type = "combined"
        elif has_native:
            clip_type = native_type
        elif has_property:
            if requested_type in ("keyframe_sequence", "curve_animation", "combined"):
                raise ValueError(f"clipType={requested_type!r} requires rig tracks")
            clip_type = "property_tracks"
        else:
            raise ValueError("the compatibility project contains no importable tracks")
        name_value = args.get("name", imported.get("name"))
        looped = args.get("looped", imported.get("looped", False))
        priority = args.get("priority", imported.get("priority", "Action"))
    else:
        clip_type = args.get("clipType", "keyframe_sequence")
        if clip_type not in {"keyframe_sequence", "curve_animation", "property_tracks", "combined"}:
            raise ValueError("clipType must be keyframe_sequence, curve_animation, property_tracks, or combined")
        default_native_type = clip_type if clip_type in {"keyframe_sequence", "curve_animation"} else "keyframe_sequence"
        native_type = args.get("nativeClipType", default_native_type)
        if native_type not in {"keyframe_sequence", "curve_animation"}:
            raise ValueError("nativeClipType must be keyframe_sequence or curve_animation")
        preset = args.get("preset", "idle")
        if preset not in {"idle", "wave", "custom"}:
            raise ValueError("preset must be idle, wave, or custom")
        if args.get("tracks") is None:
            if preset == "custom":
                raise ValueError("preset='custom' requires tracks")
            raw_native = copy.deepcopy(WAVE_TRACKS if preset == "wave" else DEFAULT_TRACKS)
        else:
            raw_native = args["tracks"]
        if clip_type == "property_tracks":
            raw_property = args.get("propertyTracks", args.get("tracks"))
            raw_native = []
        elif clip_type == "combined":
            raw_property = args.get("propertyTracks") or []
        else:
            raw_property = args.get("propertyTracks") or []
            if raw_property:
                raise ValueError("propertyTracks requires clipType='property_tracks' or 'combined'")
        name_value = args.get("name")
        looped = args.get("looped", False)
        priority = args.get("priority", "Action")

    if clip_type == "combined" and not (raw_native and raw_property):
        raise ValueError("clipType='combined' requires both rig tracks and propertyTracks")
    if clip_type == "property_tracks" and not raw_property:
        raise ValueError("property_tracks requires a non-empty property track array")
    if clip_type in {"keyframe_sequence", "curve_animation"} and not raw_native:
        raise ValueError(f"{clip_type} requires rig tracks")

    native = None
    property_clip = None
    lossy = bool(imported)
    if raw_native:
        native = {
            "clipType": native_type if clip_type != "property_tracks" else "keyframe_sequence",
            "tracks": _normalize_rig_tracks(
                raw_native, args.get("parents"), args.get("rotationEncoding", "euler"), lossy, warnings),
        }
        _prepare_native(native, args.get("root"), warnings)
    if raw_property:
        property_clip = {
            "tracks": _normalize_property_tracks(raw_property, lossy, warnings),
        }
    if native is None and property_clip is None:
        raise ValueError("no animation tracks were supplied")
    durations = []
    if native:
        durations.append(_duration(native["tracks"]))
    if property_clip:
        durations.append(_duration(property_clip["tracks"]))
    duration = max(durations)
    if duration <= 0:
        raise ValueError("animation duration must be greater than zero; add a later keyframe")
    preview_time = _number(args.get("previewTime", 0), "previewTime", 0.0, MAX_DURATION_SECONDS)
    preview_animator = args.get("previewAnimator")
    if preview_animator is not None:
        preview_animator = _safe_target(preview_animator, "previewAnimator")
    if not isinstance(looped, bool):
        raise ValueError("looped must be a boolean")
    priority = _canonical(priority, VALID_PRIORITIES, "Action", "priority")
    rotation_order = _canonical(args.get("rotationOrder"), VALID_ROTATION_ORDERS, "XYZ", "rotationOrder")
    name = _safe_name(name_value, "Clip")
    if native:
        if native["clipType"] == "keyframe_sequence":
            if any(key.get("leftTangent") is not None or key.get("rightTangent") is not None
                   for track in native["tracks"] for key in track["keyframes"]):
                raise ValueError("FloatCurve tangents require clipType='curve_animation'; Pose easing does not use them")
        elif any(key.get("easingStyle") in {"Elastic", "Bounce"}
                 for track in native["tracks"] for key in track["keyframes"]):
            warnings.append("Elastic/Bounce Pose easing was approximated with Cubic FloatCurve segments")
        native["name"] = name
        native["looped"] = looped
        native["priority"] = priority
        native["rotationOrder"] = rotation_order
        native["duration"] = _duration(native["tracks"])
    if property_clip:
        property_clip["name"] = name + "_Properties"
        property_clip["looped"] = looped
        property_clip["duration"] = _duration(property_clip["tracks"])
    if native and native["clipType"] == "keyframe_sequence":
        warnings.append("KeyframeSequence pose names and parent links must match the target rig hierarchy")
    if native and native["clipType"] == "curve_animation":
        warnings.append("CurveAnimation requires an uploaded Animation asset for game playback; preview IDs are Studio-only")
        if any(track["rotationEncoding"] == "euler" for track in native["tracks"]):
            warnings.append(
                "EulerRotationCurve keys and tangents are emitted in radians from degree-based input; "
                "the official inserted-key API does not state units, so verify angle units in a live Studio preview"
            )
    if property_clip:
        warnings.append("Property tracks are a runtime adapter, not a Roblox Animation asset; target paths are resolved in Studio")
    return {
        "name": name,
        "moduleName": "AnimationClip_" + name,
        "source": source,
        "clipType": clip_type,
        "native": native,
        "property": property_clip,
        "duration": duration,
        "previewTime": min(preview_time, duration),
        "previewAnimator": preview_animator,
        "looped": looped,
        "priority": priority,
        "warnings": list(dict.fromkeys(warnings)),
        "compatibility": compatibility,
        "keyframeCount": sum(len(track["keyframes"]) for track in (native["tracks"] if native else []) + (property_clip["tracks"] if property_clip else [])),
        "trackCount": len(native["tracks"] if native else []) + len(property_clip["tracks"] if property_clip else []),
    }


def _fmt(value: float) -> str:
    if value == 0:
        return "0"
    return format(float(value), ".12g")


def _luau(value: Any, level: int = 0) -> str:
    """Serialize validated Python data as a Luau table literal."""
    indent = "\t" * level
    child = "\t" * (level + 1)
    if isinstance(value, dict):
        if not value:
            return "{}"
        rows = []
        for key, item in value.items():
            if item is None:
                continue
            rows.append(f"{child}[{json.dumps(str(key))}] = {_luau(item, level + 1)}")
        return "{\n" + ",\n".join(rows) + f"\n{indent}}}"
    if isinstance(value, (list, tuple)):
        if not value:
            return "{}"
        return "{" + ", ".join(_luau(item, level + 1) for item in value) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _fmt(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"cannot serialize {type(value).__name__} as Luau")


_FLOAT_CURVE_HELPER = r'''
local function makeFloatCurve(keys, axis, scale)
    local curve = Instance.new("FloatCurve")
    scale = scale or 1
    for _, saved in ipairs(keys) do
        local key = FloatCurveKey.new(saved.time, saved.values[axis] * scale, Enum.KeyInterpolationMode[saved.interpolation])
        if saved.leftTangent and saved.leftTangent[axis] then
            key.LeftTangent = saved.leftTangent[axis] * scale
        end
        if saved.interpolation == "Cubic" and saved.rightTangent and saved.rightTangent[axis] then
            key.RightTangent = saved.rightTangent[axis] * scale
        end
        curve:InsertKey(key)
    end
    return curve
end
'''


def _native_body(native: dict) -> str:
    data = dict(native["data"])
    data["name"] = native["name"]
    data["duration"] = native["duration"]
    data["looped"] = native["looped"]
    data["rotationOrder"] = native["rotationOrder"]
    if native["clipType"] == "curve_animation":
        builder = r'''
local function cframeFromKey(saved)
    if saved.cframe then
        return CFrame.new(table.unpack(saved.cframe))
    end
    return CFrame.new(table.unpack(saved.position)) * CFrame.Angles(
        math.rad(saved.rotation[1]), math.rad(saved.rotation[2]), math.rad(saved.rotation[3]))
end

local function makeVectorCurve(keys)
    local curve = Instance.new("Vector3Curve")
    -- X(), Y(), and Z() return the channel FloatCurves; insert through them so
    -- the channel names are the ones Roblox's animation system expects.
    local x = curve:X()
    local y = curve:Y()
    local z = curve:Z()
    for _, saved in ipairs(keys) do
        for axis, channel in ipairs({x, y, z}) do
            local key = FloatCurveKey.new(saved.time, saved.values[axis], Enum.KeyInterpolationMode[saved.interpolation])
            if saved.leftTangent and saved.leftTangent[axis] then
                key.LeftTangent = saved.leftTangent[axis]
            end
            if saved.interpolation == "Cubic" and saved.rightTangent and saved.rightTangent[axis] then
                key.RightTangent = saved.rightTangent[axis]
            end
            channel:InsertKey(key)
        end
    end
    return curve
end

local function makeRotationCurve(keys, encoding, order)
    if encoding == "cframe" then
        local curve = Instance.new("RotationCurve")
        for _, saved in ipairs(keys) do
            local key = RotationCurveKey.new(saved.time, cframeFromKey(saved), Enum.KeyInterpolationMode[saved.interpolation])
            if saved.leftTangent then
                key.LeftTangent = saved.leftTangent
            end
            if saved.interpolation == "Cubic" and saved.rightTangent then
                key.RightTangent = saved.rightTangent
            end
            curve:InsertKey(key)
        end
        return curve
    end
    local curve = Instance.new("EulerRotationCurve")
    curve.RotationOrder = Enum.RotationOrder[order]
    local channels = {curve:X(), curve:Y(), curve:Z()}
    for _, saved in ipairs(keys) do
        for axis, channel in ipairs(channels) do
            local key = FloatCurveKey.new(saved.time, math.rad(saved.values[axis]), Enum.KeyInterpolationMode[saved.interpolation])
            if saved.leftTangent and saved.leftTangent[axis] then
                key.LeftTangent = math.rad(saved.leftTangent[axis])
            end
            if saved.interpolation == "Cubic" and saved.rightTangent and saved.rightTangent[axis] then
                key.RightTangent = math.rad(saved.rightTangent[axis])
            end
            channel:InsertKey(key)
        end
    end
    return curve
end

local function buildCurveClip(parent)
    local clip = Instance.new("CurveAnimation")
    clip.Name = DATA.name
    clip.Loop = DATA.looped
    clip.Priority = Enum.AnimationPriority.ACTION_PRIORITY
    local folders = {}
    local function ensureFolder(name, parentName)
        if folders[name] then
            return folders[name]
        end
        local folderParent = parentName and ensureFolder(parentName) or clip
        local folder = Instance.new("Folder")
        folder.Name = name
        folder.Parent = folderParent
        folders[name] = folder
        return folder
    end
    for _, node in ipairs(DATA.folders) do
        ensureFolder(node.name, node.parent)
    end
    for _, track in ipairs(DATA.tracks) do
        local folder = folders[track.joint]
        if #track.positionKeys > 0 then
            local position = makeVectorCurve(track.positionKeys)
            position.Name = "Position"
            position.Parent = folder
        end
        if #track.rotationKeys > 0 then
            local rotation = makeRotationCurve(track.rotationKeys, track.rotationEncoding, DATA.rotationOrder)
            rotation.Name = "Rotation"
            rotation.Parent = folder
        end
    end
    clip.Parent = parent
    return clip
end
'''
        # The priority is a validated enum identifier, not data from an
        # untrusted string.  Replace the placeholder without embedding arbitrary
        # Luau in the data literal.
        builder = builder.replace("Enum.AnimationPriority.ACTION_PRIORITY", "Enum.AnimationPriority." + native["priority"])
    else:
        builder = r'''
local function cframeFromKey(saved)
    if saved.cframe then
        return CFrame.new(table.unpack(saved.cframe))
    end
    return CFrame.new(table.unpack(saved.position)) * CFrame.Angles(
        math.rad(saved.rotation[1]), math.rad(saved.rotation[2]), math.rad(saved.rotation[3]))
end

local function buildKeyframeClip(parent)
    local clip = Instance.new("KeyframeSequence")
    clip.Name = DATA.name
    clip.Loop = DATA.looped
    clip.Priority = Enum.AnimationPriority.ACTION_PRIORITY
    for _, saved in ipairs(DATA.keyframes) do
        local keyframe = Instance.new("Keyframe")
        keyframe.Time = saved.time
        local poses = {}
        for _, poseData in ipairs(saved.poses) do
            local pose = Instance.new("Pose")
            pose.Name = poseData.name
            pose.CFrame = cframeFromKey(poseData)
            if poseData.weight == 0 then
                pose.Weight = 0
            else
                pose.EasingStyle = Enum.PoseEasingStyle[poseData.easingStyle]
                pose.EasingDirection = Enum.PoseEasingDirection[poseData.easingDirection]
            end
            poses[poseData.name] = pose
        end
        for _, poseData in ipairs(saved.poses) do
            local pose = poses[poseData.name]
            if poseData.parent and poses[poseData.parent] then
                poses[poseData.parent]:AddSubPose(pose)
            else
                keyframe:AddPose(pose)
            end
        end
        clip:AddKeyframe(keyframe)
    end
    clip.Parent = parent
    return clip
end
'''
        builder = builder.replace("Enum.AnimationPriority.ACTION_PRIORITY", "Enum.AnimationPriority." + native["priority"])
    return f'''--!nonstrict
-- Generated by Arena Animation Clips. Native Roblox clip data; upload for game playback.
local M = {{}}
M.Name = {json.dumps(native["name"])}
M.Duration = {_fmt(native["duration"])}
M.Looped = {'true' if native["looped"] else 'false'}
M.Priority = Enum.AnimationPriority.{native["priority"]}
local DATA = {_luau(data)}
{builder}
function M.CreateClip(parent)
    parent = parent or game:GetService("ServerStorage")
    return build__CLIP_BUILDER__(parent)
end

function M.Preview(parent, animatorPath)
    parent = parent or game:GetService("ServerStorage")
    local clip = M.CreateClip(parent)
    local contentId = game:GetService("AnimationClipProvider"):RegisterAnimationClip(clip)
    local animation = Instance.new("Animation")
    animation.Name = M.Name .. "_Preview"
    animation.AnimationId = contentId
    animation.Parent = parent
    local result = {{ok = true, clipType = DATA.clipType, contentId = tostring(contentId), studioOnly = true, playback = false, previewMode = "registration_only"}}
    if animatorPath then
        -- An explicit path avoids guessing which character should be animated.
        -- It may name an Animator, a Humanoid/AnimationController, or its rig.
        local target = game
        for segment in string.gmatch(animatorPath, "[^.]+") do
            if target == game and segment == "game" then
                -- Accept an optional leading game. component.
            else
                target = target:FindFirstChild(segment)
                if not target then
                    error("preview Animator path not found: " .. animatorPath)
                end
            end
        end
        local animator = target:IsA("Animator") and target or target:FindFirstChildOfClass("Animator")
        if not animator then
            local controller = target:FindFirstChildOfClass("AnimationController")
            animator = controller and controller:FindFirstChildOfClass("Animator")
        end
        if not animator then
            error("preview path must contain an Animator or AnimationController: " .. animatorPath)
        end
        local track = animator:LoadAnimation(animation)
        track.Looped = DATA.looped
        track.Priority = M.Priority
        track:Play(0)
        result.playback = true
        result.previewMode = "animation_track"
        result.animationTrackLoaded = true
        result.isPlaying = track.IsPlaying
        result.length = track.Length
    end
    return result
end

'''


def _property_body(property_clip: dict) -> str:
    data = {"tracks": property_clip["tracks"]}
    return f'''--!nonstrict
-- Generated by Arena Animation Clips. Typed property runtime adapter; not an Animation asset.
local M = {{}}
M.Name = {json.dumps(property_clip["name"])}
M.Duration = {_fmt(property_clip["duration"])}
M.Looped = {'true' if property_clip["looped"] else 'false'}
local DATA = {_luau(data)}
{_FLOAT_CURVE_HELPER}
local RunService = game:GetService("RunService")
M.Tracks = DATA.tracks
M._connection = nil
M._time = 0

local function resolveTarget(path)
    local current = game
    for segment in string.gmatch(path, "[^.]+") do
        current = current:FindFirstChild(segment)
        if not current then
            error("animation target not found: " .. path)
        end
    end
    return current
end

local function makeCurves(track)
    local curves = {{}}
    for axis = 1, track.channels do
        curves[axis] = makeFloatCurve(track.keyframes, axis, 1)
    end
    return curves
end

for _, track in ipairs(M.Tracks) do
    track.curves = makeCurves(track)
end

local function sampleChannels(track, timePosition)
    local values = {{}}
    for axis = 1, track.channels do
        values[axis] = track.curves[axis]:GetValueAtTime(timePosition)
    end
    return values
end

local function makeValue(track, values)
    if track.type == "number" then
        return values[1]
    elseif track.type == "boolean" then
        return values[1] >= 0.5
    elseif track.type == "vector2" then
        return Vector2.new(values[1], values[2])
    elseif track.type == "vector3" then
        return Vector3.new(values[1], values[2], values[3])
    elseif track.type == "color3" then
        return Color3.new(values[1], values[2], values[3])
    elseif track.type == "udim2" then
        return UDim2.new(UDim.new(values[1], values[2]), UDim.new(values[3], values[4]))
    elseif track.type == "cframe" then
        return CFrame.new(table.unpack(values))
    end
    error("unsupported property type: " .. track.type)
end

local function plainValue(track, values)
    if track.type == "number" then
        return values[1]
    elseif track.type == "boolean" then
        return values[1] >= 0.5
    end
    local result = {{}}
    for index, value in ipairs(values) do
        result[index] = value
    end
    return result
end

function M.SampleAll(timePosition)
    local result = {{}}
    for _, track in ipairs(M.Tracks) do
        result[track.target .. "." .. track.property] = plainValue(track, sampleChannels(track, timePosition))
    end
    return result
end

function M.SetTime(timePosition)
    for _, track in ipairs(M.Tracks) do
        local target = track.targetInstance or resolveTarget(track.target)
        target[track.property] = makeValue(track, sampleChannels(track, timePosition))
    end
end

function M.Play()
    if M._connection then
        return {{ok = true, alreadyPlaying = true}}
    end
    -- Resolve every target before connecting, so a missing target cannot leave
    -- a partially running animation with no error.
    for _, track in ipairs(M.Tracks) do
        track.targetInstance = resolveTarget(track.target)
    end
    M._time = 0
    M._connection = RunService.Heartbeat:Connect(function(deltaTime)
        M._time += deltaTime
        if M._time > M.Duration then
            if M.Looped then
                M._time = M._time % M.Duration
            else
                M._time = M.Duration
                M.SetTime(M._time)
                M.Stop()
                return
            end
        end
        M.SetTime(M._time)
    end)
    return {{ok = true, playing = true}}
end

function M.Stop()
    if M._connection then
        M._connection:Disconnect()
        M._connection = nil
    end
    return {{ok = true, playing = false}}
end

function M.Preview(timePosition)
    local at = math.clamp(timePosition or 0, 0, M.Duration)
    return {{ok = true, time = at, values = M.SampleAll(at), studioOnly = true}}
end

'''


def generate_native_source(native: dict, preview: bool = False, animator_path: str | None = None) -> str:
    builder = "buildCurveClip" if native["clipType"] == "curve_animation" else "buildKeyframeClip"
    body = _native_body(native).replace("build__CLIP_BUILDER__", builder)
    if preview:
        path = json.dumps(animator_path) if animator_path else "nil"
        body += f'return M.Preview(game:GetService("ServerStorage"), {path})\n'
    else:
        body += "return M\n"
    return body


def generate_property_source(property_clip: dict, preview: bool = False, preview_time: float = 0) -> str:
    body = _property_body(property_clip)
    if preview:
        body += f"return M.Preview({_fmt(preview_time)})\n"
    else:
        body += "return M\n"
    return body


def _sample_keys(keys: list[dict], at: float, looped: bool, duration: float) -> list[float]:
    if looped and duration > 0:
        at = at % duration
    else:
        at = min(max(at, 0.0), duration)
    if at <= keys[0]["time"]:
        return list(keys[0]["values"] if "values" in keys[0] else keys[0]["position"])
    if at >= keys[-1]["time"]:
        return list(keys[-1]["values"] if "values" in keys[-1] else keys[-1]["position"])
    for index in range(len(keys) - 1):
        first, second = keys[index], keys[index + 1]
        if first["time"] <= at <= second["time"]:
            span = second["time"] - first["time"]
            alpha = (at - first["time"]) / span if span else 0.0
            mode = first["interpolation"].lower()
            if mode == "constant":
                return list(first.get("values", first.get("position")))
            first_values = first.get("values", first.get("position"))
            second_values = second.get("values", second.get("position"))
            if mode == "cubic":
                # RotationCurve tangents are scalar and belong to rotation,
                # not to this position-only offline preview. Euler and property
                # tangents are channel arrays and are used normally.
                left = first.get("rightTangent") or [0.0] * len(first_values)
                right = second.get("leftTangent") or [0.0] * len(second_values)
                if not isinstance(left, (list, tuple)):
                    left = [0.0] * len(first_values)
                if not isinstance(right, (list, tuple)):
                    right = [0.0] * len(second_values)
                h00 = 2 * alpha ** 3 - 3 * alpha ** 2 + 1
                h10 = alpha ** 3 - 2 * alpha ** 2 + alpha
                h01 = -2 * alpha ** 3 + 3 * alpha ** 2
                h11 = alpha ** 3 - alpha ** 2
                return [
                    h00 * a + h10 * span * m0 + h01 * b + h11 * span * m1
                    for a, b, m0, m1 in zip(first_values, second_values, left, right, strict=True)
                ]
            return [a + (b - a) * alpha for a, b in zip(first_values, second_values, strict=True)]
    return list(keys[-1].get("values", keys[-1].get("position")))


def _offline_samples(clip: dict) -> dict:
    result = {}
    if clip.get("property"):
        for track in clip["property"]["tracks"]:
            values = _sample_keys(track["keyframes"], clip["previewTime"], clip["looped"], clip["duration"])
            result[track["target"] + "." + track["property"]] = values[0] if track["type"] in {"number", "boolean"} else values
            if track["type"] == "boolean":
                result[track["target"] + "." + track["property"]] = values[0] >= 0.5
    if clip.get("native"):
        poses = {}
        native_duration = clip["native"]["duration"]
        for track in clip["native"]["tracks"]:
            # The native preview data uses position for a compact deterministic
            # scrub preview. CFrame rotation is intentionally not fake-converted
            # to Euler angles here; callers can inspect the exact CFrame keys.
            values = _sample_keys(track["keyframes"], clip["previewTime"], clip["looped"], native_duration)
            poses[track["joint"]] = {"position": values}
        result["poses"] = poses
    return result


def build_clip(args: dict) -> dict:
    """Validate a request and return generated module/preview source."""
    clip = _normalize(args)
    native = clip["native"]
    property_clip = clip["property"]
    native_source = generate_native_source(native) if native else None
    property_source = generate_property_source(property_clip) if property_clip else None
    result = {
        "ok": True,
        "name": clip["name"],
        "moduleName": clip["moduleName"],
        "clipType": clip["clipType"],
        "nativeClipType": native["clipType"] if native else None,
        "source": clip["source"],
        "duration": clip["duration"],
        "previewTime": clip["previewTime"],
        "previewAnimator": clip["previewAnimator"],
        "keyframeCount": clip["keyframeCount"],
        "trackCount": clip["trackCount"],
        "moduleSource": native_source or property_source,
        "propertyModuleName": clip["name"] + "_Properties" if native and property_clip else None,
        "propertyModuleSource": property_source if native and property_clip else None,
        "previewSource": generate_native_source(native, preview=True, animator_path=clip["previewAnimator"]) if native else None,
        "propertyPreviewSource": generate_property_source(property_clip, preview=True, preview_time=clip["previewTime"]) if property_clip else None,
        "sampled": _offline_samples(clip),
        "warnings": list(clip["warnings"]),
        "compatibility": clip["compatibility"],
        "installedInStudio": False,
        "previewedInStudio": False,
        "studioPath": None,
        "studioPreview": None,
    }
    if native:
        result["generatedKeyframeCount"] = native.get("generatedKeyframeCount")
        result["nativeTracks"] = native["tracks"]
    if property_clip:
        result["propertyTracks"] = property_clip["tracks"]
    return result


__all__ = ["build_clip", "generate_native_source", "generate_property_source"]
