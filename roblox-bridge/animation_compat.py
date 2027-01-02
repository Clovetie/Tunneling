"""Reviewed open-source animation-project adapters.

These adapters deliberately normalize data instead of installing or executing a
third-party plugin.  The source audits and license notes are kept in
``docs/ANIMATION_PLUGINS.md``.  In particular, Animora's JSON clip format is
useful for interchange, while UIAnimator's ModuleScript format is not a Roblox
Animation asset and is not silently treated as one.

Attribution:
- Animora, https://github.com/Dofly2003/Animora- , MIT license.  The saved
  ``version=1``/``tracks``/``{t, cf, e, d}`` shape was reviewed in
  ``src/Core/Serialize.luau`` and ``src/Core/Model.luau``.
- UIAnimatorV2, https://github.com/ok-liam/UIAnimatorV2 , MIT license.  The
  typed number/vector/color/UDim2/boolean curve concepts were reviewed in
  ``src/server/UIAnimatorV2/src/data/Serializer.lua`` and ``curves``.  Its
  player and serializer are not copied; this module accepts an explicitly
  extracted, JSON-safe representation instead.
- Eclipse Animator MCP, https://github.com/PraagyaLamsal/Eclipse-Animator-MCP ,
  MIT bridge source.  The reviewed ``get_animation``/``save_animation`` JSON
  shape uses ``keyframes`` and per-pose ``pos``/degree-based ``rot`` values.
  ``eclipse_to_args`` accepts that data only; the live version-pinned,
  privileged command bridge was not merged.
- MyAnimator, https://github.com/realllityyt/myanimator , MIT license.  Its
  native KeyframeSequence/CFrame and quaternion playback code was reviewed as
  a reference only.  The snapshot does not define a safe JSON export format,
  so this module does not claim a MyAnimator importer.
"""

from __future__ import annotations

import copy
import math
from typing import Any


ANIMORA_REPOSITORY = "https://github.com/Dofly2003/Animora-"
UI_ANIMATOR_REPOSITORY = "https://github.com/ok-liam/UIAnimatorV2"
ECLIPSE_MCP_REPOSITORY = "https://github.com/PraagyaLamsal/Eclipse-Animator-MCP"
MYANIMATOR_REPOSITORY = "https://github.com/realllityyt/myanimator"

COMPATIBILITY_SOURCES = {
    "animora": {
        "repository": ANIMORA_REPOSITORY,
        "license": "MIT",
        "reuse": "JSON data normalization and reviewed easing/hierarchy concepts; no plugin code installed",
    },
    "ui_animator": {
        "repository": UI_ANIMATOR_REPOSITORY,
        "license": "MIT",
        "reuse": "Typed property-track concepts only; no player/serializer code copied",
    },
    "eclipse_mcp": {
        "repository": ECLIPSE_MCP_REPOSITORY,
        "license": "MIT bridge source; Eclipse model/AI bundle is separate",
        "reuse": "Data-only get_animation/save_animation JSON poses; no live privileged passthrough merged",
    },
    "myanimator": {
        "repository": MYANIMATOR_REPOSITORY,
        "license": "MIT",
        "reuse": "Reference only: native KeyframeSequence/CFrame and quaternion playback concepts; no plugin code or JSON importer merged",
    },
}

# Keep this key spelled with a underscore in code while accepting the common
# UIAnimator spelling at the MCP boundary.
UI_SOURCE_ALIASES = {"ui_animator", "ui-animator", "uianimator"}

POSE_EASING_STYLES = frozenset({"Linear", "Constant", "Cubic", "CubicV2", "Elastic", "Bounce"})
POSE_EASING_DIRECTIONS = frozenset({"In", "Out", "InOut"})
ANIMORA_EASING_STYLES = frozenset({
    "Linear", "Constant", "Sine", "Quad", "Cubic", "CubicV2", "Quart", "Quint",
    "Exponential", "Circular", "Back", "Elastic", "Bounce",
})


def _title(value: Any, fallback: str) -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    if not text:
        return fallback
    return text[:1].upper() + text[1:]


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _array(value: Any, length: int, label: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != length:
        raise ValueError(f"{label} must contain {length} numbers")
    return [_number(item, f"{label}[{index}]") for index, item in enumerate(value)]


def _saved_keyframes(value: Any, label: str) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    result = []
    for index, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"{label}[{index}] must be an object")
        # Animora Serialize.luau uses t/cf/e/d.  Accept the longer names too so
        # hand-written interchange files can be reviewed without a conversion.
        at = raw.get("t", raw.get("time"))
        components = raw.get("cf", raw.get("cframe"))
        if components is None and isinstance(raw.get("value"), (list, tuple)):
            components = raw["value"]
        if components is None:
            raise ValueError(f"{label}[{index}] needs cf/cframe components")
        result.append({
            "time": _number(at, f"{label}[{index}].time"),
            "cframe": _array(components, 12, f"{label}[{index}].cf"),
            "easingStyle": _title(raw.get("e", raw.get("easingStyle")), "Linear"),
            "easingDirection": _title(raw.get("d", raw.get("easingDirection")), "In"),
        })
    return result


def _animora_tracks(project: dict) -> list[tuple[str, list[dict]]]:
    raw_tracks = project.get("tracks")
    if isinstance(raw_tracks, dict):
        return [(str(name), _saved_keyframes(keys, f"tracks.{name}")) for name, keys in raw_tracks.items()]
    if isinstance(raw_tracks, list):
        result = []
        for index, track in enumerate(raw_tracks, 1):
            if not isinstance(track, dict):
                raise ValueError(f"tracks[{index}] must be an object")
            name = track.get("jointName", track.get("joint", track.get("name")))
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"tracks[{index}] needs jointName")
            result.append((name.strip(), _saved_keyframes(track.get("keyframes"), f"tracks[{index}].keyframes")))
        return result
    raise ValueError("Animora project tracks must be an object or an array")


def animora_to_args(project: dict, parents: dict | None = None) -> dict:
    """Convert Animora's reviewed saved-clip JSON into neutral track data.

    Camera and FOV tracks become runtime property tracks.  They are *not*
    represented as native AnimationClip channels because arbitrary Camera
    properties are not a general CurveAnimation contract.
    """
    if not isinstance(project, dict):
        raise ValueError("Animora project must be an object")
    if project.get("version") != 1:
        raise ValueError("Animora compatibility requires project version 1")
    raw_tracks = _animora_tracks(project)
    parent_map = dict(parents or {})
    if isinstance(project.get("parents"), dict):
        parent_map.update({str(k): str(v) for k, v in project["parents"].items()})

    rig_tracks = []
    property_tracks = []
    warnings = []
    omitted = []
    for joint, saved in raw_tracks:
        if not saved:
            continue
        if joint == "@Camera":
            property_tracks.append({
                "target": "Workspace.CurrentCamera",
                "property": "CFrame",
                "type": "cframe",
                "keyframes": [
                    {
                        "time": key["time"], "value": key["cframe"],
                        "interpolation": _animora_interpolation(key["easingStyle"], warnings),
                    }
                    for key in saved
                ],
            })
            continue
        if joint == "@CameraFOV":
            property_tracks.append({
                "target": "Workspace.CurrentCamera",
                "property": "FieldOfView",
                "type": "number",
                "keyframes": [
                    {
                        "time": key["time"], "value": key["cframe"][0],
                        "interpolation": _animora_interpolation(key["easingStyle"], warnings),
                    }
                    for key in saved
                ],
            })
            continue
        if joint.startswith("@"):
            omitted.append(joint)
            warnings.append(f"Unsupported Animora special track {joint!r} was not imported")
            continue
        keyframes = []
        for key in saved:
            style = key["easingStyle"]
            direction = key["easingDirection"]
            if style not in ANIMORA_EASING_STYLES:
                warnings.append(f"Animora track {joint!r} has unknown easing {style!r}; using Linear")
                style = "Linear"
            if direction not in POSE_EASING_DIRECTIONS:
                warnings.append(f"Animora track {joint!r} has unknown easing direction {direction!r}; using In")
                direction = "In"
            keyframes.append({
                "time": key["time"], "cframe": key["cframe"],
                "easingStyle": style, "easingDirection": direction,
            })
        rig_tracks.append({
            "joint": joint,
            "parent": parent_map.get(joint),
            "keyframes": keyframes,
        })
    if not parent_map:
        warnings.append(
            "Animora saved JSON has no rig hierarchy; parent links must be supplied "
            "for reliable KeyframeSequence playback"
        )
    if omitted:
        warnings.append("Unsupported special tracks omitted: " + ", ".join(sorted(set(omitted))))
    return {
        "name": project.get("name") or "AnimoraImport",
        "looped": project.get("looped") is True,
        "priority": _title(project.get("priority"), "Action"),
        "tracks": rig_tracks,
        "propertyTracks": property_tracks,
        "warnings": list(dict.fromkeys(warnings)),
        "compatibility": {
            "source": "animora",
            "repository": ANIMORA_REPOSITORY,
            "license": "MIT",
            "format": "Animora saved clip version 1",
            "cameraTracks": "runtime property adapter, not a native Animation asset",
        },
    }


def _animora_interpolation(style: str, warnings: list[str]) -> str:
    if style == "Linear":
        return "Linear"
    if style == "Constant":
        return "Constant"
    if style in {"Cubic", "CubicV2"}:
        return "Cubic"
    warnings.append(
        f"Animora easing {style!r} cannot be represented exactly by FloatCurve; "
        "using Cubic approximation"
    )
    return "Cubic"


def eclipse_to_args(project: dict, parents: dict | None = None) -> dict:
    """Normalize Eclipse Animator's JSON keyframes without its live MCP bridge.

    Eclipse's public pose shape is ``{pos: [x,y,z], rot: [x,y,z], easing,
    direction}`` with rotations in degrees.  Some exports also contain a
    12-component ``cf``.  The JSON has no rig tree, so callers supply ``parents``
    just as they do for Animora; no Studio rig is queried or modified here.
    """
    if not isinstance(project, dict):
        raise ValueError("Eclipse project must be an object")
    looped = project.get("loop", project.get("looped", False))
    if not isinstance(looped, bool):
        raise ValueError("Eclipse project loop must be a boolean")
    frames = project.get("keyframes")
    if not isinstance(frames, list) or not frames:
        raise ValueError("Eclipse compatibility requires a non-empty keyframes array")
    parent_map = dict(parents or {})
    if isinstance(project.get("parents"), dict):
        parent_map.update({str(k): str(v) for k, v in project["parents"].items()})
    warnings: list[str] = []
    tracks: dict[str, list[dict]] = {}
    for frame_index, frame in enumerate(frames, 1):
        if not isinstance(frame, dict):
            raise ValueError(f"keyframes[{frame_index}] must be an object")
        at = _number(frame.get("time", frame.get("t")), f"keyframes[{frame_index}].time")
        poses = frame.get("poses")
        if not isinstance(poses, dict):
            raise ValueError(f"keyframes[{frame_index}].poses must be an object")
        if not poses:
            warnings.append(f"keyframes[{frame_index}] has no poses; no track key was emitted")
            continue
        for part, raw_pose in poses.items():
            if not isinstance(part, str) or not part.strip():
                raise ValueError(f"keyframes[{frame_index}].poses contains an invalid part name")
            if not isinstance(raw_pose, dict):
                raise ValueError(f"keyframes[{frame_index}].poses.{part} must be an object")
            weight = raw_pose.get("weight", 1)
            if weight is False or (isinstance(weight, (int, float)) and not isinstance(weight, bool) and weight == 0):
                continue
            if weight is not True and weight != 1:
                warnings.append(f"Eclipse pose {part!r} has unsupported weight {weight!r}; using weight 1")
            label = f"keyframes[{frame_index}].poses.{part}"
            raw_cframe = raw_pose.get("cf", raw_pose.get("cframe"))
            raw_position = raw_pose.get("pos", raw_pose.get("position"))
            raw_rotation = raw_pose.get("rot", raw_pose.get("rotation"))
            key: dict = {"time": at}
            if raw_cframe is not None:
                if raw_position is not None or raw_rotation is not None:
                    raise ValueError(f"{label} cannot combine cf with pos/rot")
                key["cframe"] = _array(raw_cframe, 12, f"{label}.cf")
            else:
                key["position"] = _array(raw_position if raw_position is not None else [0, 0, 0], 3, f"{label}.pos")
                key["rotation"] = _array(raw_rotation if raw_rotation is not None else [0, 0, 0], 3, f"{label}.rot")
            style = _title(raw_pose.get("easing", raw_pose.get("easingStyle")), "Linear")
            direction = _title(raw_pose.get("direction", raw_pose.get("easingDirection")), "In")
            if style not in POSE_EASING_STYLES:
                warnings.append(f"Eclipse pose {part!r} has unknown easing {style!r}; using Linear")
                style = "Linear"
            if direction not in POSE_EASING_DIRECTIONS:
                warnings.append(f"Eclipse pose {part!r} has unknown easing direction {direction!r}; using In")
                direction = "In"
            key["easingStyle"] = style
            key["easingDirection"] = direction
            tracks.setdefault(part.strip(), []).append(key)
    if not tracks:
        raise ValueError("the Eclipse project contains no weighted poses")
    rig_tracks = []
    for part, keys in tracks.items():
        keys.sort(key=lambda key: key["time"])
        for previous, current in zip(keys, keys[1:], strict=False):
            if previous["time"] == current["time"]:
                raise ValueError(f"Eclipse track {part!r} has duplicate keyframe time {current['time']}")
        rig_tracks.append({"joint": part, "parent": parent_map.get(part), "keyframes": keys})
    if not parent_map:
        warnings.append(
            "Eclipse JSON has no rig hierarchy; parent links must be supplied "
            "for reliable KeyframeSequence playback"
        )
    if project.get("markers"):
        warnings.append("Eclipse keyframe markers were not imported; the native adapter does not define marker events")
    if project.get("ignored"):
        warnings.append("Eclipse reported ignored poses that were not present in the importable keyframes")
    return {
        "name": project.get("name") or "EclipseImport",
        "looped": looped,
        "priority": _title(project.get("priority"), "Action"),
        "tracks": rig_tracks,
        "warnings": list(dict.fromkeys(warnings)),
        "compatibility": {
            "source": "eclipse_mcp",
            "repository": ECLIPSE_MCP_REPOSITORY,
            "license": "MIT bridge source; Eclipse model/AI bundle is separate",
            "format": "Eclipse Animator JSON keyframes; pos/rot in degrees or 12-component cf",
            "liveBridge": False,
        },
    }


def _udim2_value(value: Any, label: str) -> list[float]:
    if isinstance(value, (list, tuple)):
        return _array(value, 4, label)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be [xScale,xOffset,yScale,yOffset] or a UDim2 object")
    # Accept both lower-case JSON and the capitalized fields used by Luau
    # serializers.  UDim2 is stored as X scale/offset then Y scale/offset.
    def component(axis: str) -> list[float]:
        raw = value.get(axis, value.get(axis.upper()))
        if not isinstance(raw, dict):
            raise ValueError(f"{label}.{axis} must be an object with scale and offset")
        scale = raw.get("scale", raw.get("Scale"))
        offset = raw.get("offset", raw.get("Offset"))
        return [_number(scale, f"{label}.{axis}.scale"), _number(offset, f"{label}.{axis}.offset")]
    return component("x") + component("y")


def _property_value(value: Any, kind: str, label: str) -> list[float]:
    if kind in {"number", "boolean"} and isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    if kind in {"number", "boolean"}:
        if kind == "boolean":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if value not in (0, 1):
                    raise ValueError(f"{label} boolean channel must be 0 or 1")
                value = bool(value)
            if not isinstance(value, bool):
                raise ValueError(f"{label} must be true or false")
            return [1.0 if value else 0.0]
        return [_number(value, label)]
    lengths = {"vector2": 2, "vector3": 3, "color3": 3, "cframe": 12}
    if kind == "udim2":
        return _udim2_value(value, label)
    if kind not in lengths:
        raise ValueError(f"unsupported property type {kind!r}")
    return _array(value, lengths[kind], label)


def _ui_keyframes(raw: Any, kind: str, label: str, warnings: list[str]) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{label} needs a non-empty keyframe array")
    result = []
    for index, key in enumerate(raw, 1):
        if not isinstance(key, dict):
            raise ValueError(f"{label}[{index}] must be an object")
        at = key.get("time", key.get("t"))
        value = key.get("value", key.get("values"))
        if value is None:
            raise ValueError(f"{label}[{index}] needs value")
        mode = _title(key.get("interpolation", key.get("mode")), "Constant" if kind == "boolean" else "Linear")
        if mode not in {"Constant", "Linear", "Cubic"}:
            warnings.append(f"{label}[{index}] has unsupported interpolation {mode!r}; using Linear")
            mode = "Linear"
        if kind == "boolean" and mode != "Constant":
            warnings.append(f"{label}[{index}] boolean keys use Constant interpolation")
            mode = "Constant"
        result.append({
            "time": _number(at, f"{label}[{index}].time"),
            "value": _property_value(value, kind, f"{label}[{index}].value"),
            "interpolation": mode,
        })
    return result


def ui_animation_to_args(project: dict) -> dict:
    """Convert an extracted UIAnimator-style JSON description.

    The input is intentionally a neutral JSON representation, not a claim that
    this function can parse an arbitrary UIAnimator ModuleScript.  A live
    ModuleScript import would first need a reviewed Studio reader and a defined
    schema for its ObjectValue/FloatCurve hierarchy.
    """
    if not isinstance(project, dict):
        raise ValueError("UIAnimator project must be an object")
    raw_tracks = project.get("propertyTracks", project.get("tracks"))
    if isinstance(raw_tracks, dict):
        raw_tracks = [dict(value, target=value.get("target", name)) if isinstance(value, dict) else value
                      for name, value in raw_tracks.items()]
    if not isinstance(raw_tracks, list) or not raw_tracks:
        raise ValueError("UIAnimator compatibility requires a non-empty propertyTracks array")
    warnings = []
    tracks = []
    for index, raw in enumerate(raw_tracks, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"propertyTracks[{index}] must be an object")
        target = raw.get("target", raw.get("gui", raw.get("associatedGui")))
        prop = raw.get("property", raw.get("name"))
        kind = _title(raw.get("type", raw.get("curveType")), "number").lower()
        if kind == "boolean":
            kind = "boolean"
        elif kind == "udim2":
            kind = "udim2"
        elif kind not in {"number", "vector2", "vector3", "color3", "cframe"}:
            raise ValueError(f"propertyTracks[{index}] has unsupported type {kind!r}")
        if not isinstance(target, str) or not target.strip() or not isinstance(prop, str) or not prop.strip():
            raise ValueError(f"propertyTracks[{index}] needs target and property")
        tracks.append({
            "target": target.strip(), "property": prop.strip(), "type": kind,
            "keyframes": _ui_keyframes(raw.get("keyframes"), kind, f"propertyTracks[{index}].keyframes", warnings),
        })
    warnings.append(
        "UIAnimator compatibility consumes extracted JSON only; its ModuleScript "
        "player/serializer is not executed or imported"
    )
    return {
        "name": project.get("name") or "UIAnimatorImport",
        "looped": project.get("looped") is True,
        "priority": _title(project.get("priority"), "Action"),
        "propertyTracks": tracks,
        "warnings": warnings,
        "compatibility": {
            "source": "ui_animator",
            "repository": UI_ANIMATOR_REPOSITORY,
            "license": "MIT",
            "format": "extracted UIAnimator-style typed property JSON",
            "runtimeOnly": True,
        },
    }


def normalize_source_name(source: str) -> str:
    value = str(source or "native").strip().lower()
    if value in UI_SOURCE_ALIASES:
        return "ui_animator"
    if value in {"animora", "native", "eclipse_mcp", "eclipse", "myanimator", "my_animator"}:
        if value in {"eclipse", "eclipse_mcp"}:
            return "eclipse_mcp"
        if value in {"myanimator", "my_animator"}:
            return "myanimator"
        return value
    raise ValueError(f"unknown animation compatibility source {source!r}")


def compatibility_metadata(source: str) -> dict:
    return copy.deepcopy(COMPATIBILITY_SOURCES.get(source, {}))


__all__ = [
    "ANIMORA_REPOSITORY", "UI_ANIMATOR_REPOSITORY", "ECLIPSE_MCP_REPOSITORY", "MYANIMATOR_REPOSITORY",
    "COMPATIBILITY_SOURCES", "animora_to_args", "ui_animation_to_args", "eclipse_to_args",
    "normalize_source_name", "compatibility_metadata",
]
