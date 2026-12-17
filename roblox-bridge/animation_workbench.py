"""Small, deterministic Motor6D animation clip authoring helpers.

This produces a Luau ModuleScript track, not a Roblox-uploaded Animation asset.
The generated clip is applied through Motor6D.Transform so it can be authored,
reviewed and preview-scrubbed without an animation-upload credential or a Studio
session. A real Roblox rig is still required to verify the pose in-engine.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any


MAX_TRACKS = 24
MAX_KEYFRAMES_PER_TRACK = 64
MAX_TOTAL_KEYFRAMES = 256
MAX_DURATION_SECONDS = 120.0
MAX_POSITION_STUDS = 128.0
MAX_ROTATION_DEGREES = 3600.0
VALID_PRIORITIES = ("Core", "Idle", "Movement", "Action", "Action2", "Action3", "Action4")
VALID_PRESETS = ("idle_breathe", "walk_cycle", "wave", "jump", "custom")


def _kf(time: float, position=(0, 0, 0), rotation=(0, 0, 0)) -> dict:
    return {"time": time, "position": list(position), "rotation": list(rotation)}


PRESETS = {
    "idle_breathe": [
        {"joint": "RootJoint", "keyframes": [
            _kf(0.0), _kf(0.8, (0, 0.12, 0), (0, 0, 1.5)), _kf(1.6),
        ]},
        {"joint": "Neck", "keyframes": [
            _kf(0.0, rotation=(1.5, 0, 0)), _kf(0.8, rotation=(-1.0, 0, 0)),
            _kf(1.6, rotation=(1.5, 0, 0)),
        ]},
    ],
    "walk_cycle": [
        {"joint": "Root", "keyframes": [
            _kf(0.0), _kf(0.2, (0, 0.08, 0), (2, 0, 0)), _kf(0.4),
            _kf(0.6, (0, 0.08, 0), (-2, 0, 0)), _kf(0.8),
        ]},
        {"joint": "LeftHip", "keyframes": [
            _kf(0.0, rotation=(28, 0, 0)), _kf(0.2), _kf(0.4, rotation=(-28, 0, 0)),
            _kf(0.6), _kf(0.8, rotation=(28, 0, 0)),
        ]},
        {"joint": "RightHip", "keyframes": [
            _kf(0.0, rotation=(-28, 0, 0)), _kf(0.2), _kf(0.4, rotation=(28, 0, 0)),
            _kf(0.6), _kf(0.8, rotation=(-28, 0, 0)),
        ]},
        {"joint": "LeftShoulder", "keyframes": [
            _kf(0.0, rotation=(-22, 0, 0)), _kf(0.2), _kf(0.4, rotation=(22, 0, 0)),
            _kf(0.6), _kf(0.8, rotation=(-22, 0, 0)),
        ]},
        {"joint": "RightShoulder", "keyframes": [
            _kf(0.0, rotation=(22, 0, 0)), _kf(0.2), _kf(0.4, rotation=(-22, 0, 0)),
            _kf(0.6), _kf(0.8, rotation=(22, 0, 0)),
        ]},
    ],
    "wave": [
        {"joint": "RightShoulder", "keyframes": [
            _kf(0.0, rotation=(0, 0, 18)), _kf(0.25, rotation=(0, 0, 145)),
            _kf(0.5, rotation=(0, 0, 118)), _kf(0.75, rotation=(0, 0, 150)),
            _kf(1.0, rotation=(0, 0, 118)), _kf(1.25, rotation=(0, 0, 145)),
            _kf(1.5, rotation=(0, 0, 18)),
        ]},
        {"joint": "RightElbow", "keyframes": [
            _kf(0.0), _kf(0.25, rotation=(0, 0, -28)), _kf(1.25, rotation=(0, 0, -28)),
            _kf(1.5),
        ]},
    ],
    "jump": [
        {"joint": "Root", "keyframes": [
            _kf(0.0), _kf(0.18, (0, 0.18, 0), (-8, 0, 0)),
            _kf(0.48, (0, 1.0, 0), (4, 0, 0)), _kf(0.78, (0, 0.2, 0), (8, 0, 0)), _kf(1.0),
        ]},
        {"joint": "LeftHip", "keyframes": [
            _kf(0.0), _kf(0.18, rotation=(-12, 0, -8)), _kf(0.48, rotation=(25, 0, -12)),
            _kf(0.78, rotation=(-8, 0, -4)), _kf(1.0),
        ]},
        {"joint": "RightHip", "keyframes": [
            _kf(0.0), _kf(0.18, rotation=(-12, 0, 8)), _kf(0.48, rotation=(25, 0, 12)),
            _kf(0.78, rotation=(-8, 0, 4)), _kf(1.0),
        ]},
        {"joint": "LeftShoulder", "keyframes": [
            _kf(0.0), _kf(0.18, rotation=(0, 0, -28)), _kf(0.48, rotation=(0, 0, -72)),
            _kf(0.78, rotation=(0, 0, -25)), _kf(1.0),
        ]},
        {"joint": "RightShoulder", "keyframes": [
            _kf(0.0), _kf(0.18, rotation=(0, 0, 28)), _kf(0.48, rotation=(0, 0, 72)),
            _kf(0.78, rotation=(0, 0, 25)), _kf(1.0),
        ]},
    ],
}


def _number(value: Any, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or number < low or number > high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}")
    return round(number, 4)


def _vector(value: Any, label: str, limit: float) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{label} must be an array of three numbers")
    return [_number(v, f"{label}[{index}]", -limit, limit) for index, v in enumerate(value)]


def _safe_name(value: Any, fallback: str) -> str:
    raw = str(value or fallback).strip()
    clean = re.sub(r"[^A-Za-z0-9_]", "_", raw)[:40].strip("_")
    if not clean:
        clean = fallback
    if not clean[0].isalpha():
        clean = "Clip_" + clean
    return clean


def validate_animation_args(args: dict) -> dict:
    """Return a normalized clip description or raise a friendly ``ValueError``."""
    if not isinstance(args, dict):
        raise ValueError("animation arguments must be an object")
    preset = args.get("preset", "idle_breathe")
    if preset not in VALID_PRESETS:
        raise ValueError(f"preset must be one of: {', '.join(VALID_PRESETS)}")

    if preset == "custom":
        input_tracks = args.get("tracks")
        if not isinstance(input_tracks, list) or not input_tracks:
            raise ValueError("custom animations require a non-empty tracks array")
    else:
        if args.get("tracks") not in (None, []):
            raise ValueError("provide custom tracks only when preset='custom'")
        input_tracks = PRESETS[preset]

    if len(input_tracks) > MAX_TRACKS:
        raise ValueError(f"tracks may contain at most {MAX_TRACKS} joints")
    priority = args.get("priority", "Action")
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"priority must be one of: {', '.join(VALID_PRIORITIES)}")

    name = _safe_name(args.get("name"), preset)
    looped = args.get("looped", preset in ("idle_breathe", "walk_cycle"))
    if not isinstance(looped, bool):
        raise ValueError("looped must be a boolean")

    seen_joints: set[str] = set()
    total_keyframes = 0
    tracks = []
    for track_index, raw_track in enumerate(input_tracks, 1):
        if not isinstance(raw_track, dict):
            raise ValueError(f"track #{track_index} must be an object")
        unknown_track = set(raw_track) - {"joint", "keyframes"}
        if unknown_track:
            raise ValueError(f"track #{track_index} has unknown field(s): {', '.join(sorted(unknown_track))}")
        joint = raw_track.get("joint")
        if not isinstance(joint, str) or not joint.strip() or len(joint) > 64:
            raise ValueError(f"track #{track_index} needs a joint name between 1 and 64 characters")
        joint = joint.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_ -]{0,63}", joint):
            raise ValueError(f"joint name {joint!r} must use letters, numbers, spaces, underscores or hyphens")
        if joint in seen_joints:
            raise ValueError(f"joint {joint!r} appears more than once")
        seen_joints.add(joint)

        raw_keyframes = raw_track.get("keyframes")
        if not isinstance(raw_keyframes, list) or not raw_keyframes:
            raise ValueError(f"track {joint!r} needs at least one keyframe")
        if len(raw_keyframes) > MAX_KEYFRAMES_PER_TRACK:
            raise ValueError(f"track {joint!r} may contain at most {MAX_KEYFRAMES_PER_TRACK} keyframes")
        total_keyframes += len(raw_keyframes)
        if total_keyframes > MAX_TOTAL_KEYFRAMES:
            raise ValueError(f"animation may contain at most {MAX_TOTAL_KEYFRAMES} keyframes total")

        keyframes = []
        previous_time = -1.0
        for key_index, raw_key in enumerate(raw_keyframes, 1):
            if not isinstance(raw_key, dict):
                raise ValueError(f"keyframe {key_index} on {joint!r} must be an object")
            unknown_key = set(raw_key) - {"time", "position", "rotation"}
            if unknown_key:
                raise ValueError(f"keyframe {key_index} on {joint!r} has unknown field(s): {', '.join(sorted(unknown_key))}")
            at = _number(raw_key.get("time"), f"{joint} keyframe time", 0.0, MAX_DURATION_SECONDS)
            if at <= previous_time:
                raise ValueError(f"keyframe times for {joint!r} must be strictly increasing")
            previous_time = at
            position = _vector(raw_key.get("position", [0, 0, 0]), f"{joint} position", MAX_POSITION_STUDS)
            rotation = _vector(raw_key.get("rotation", [0, 0, 0]), f"{joint} rotation", MAX_ROTATION_DEGREES)
            keyframes.append({"time": at, "position": position, "rotation": rotation})
        tracks.append({"joint": joint, "keyframes": keyframes})

    duration = max((track["keyframes"][-1]["time"] for track in tracks), default=0.0)
    if duration <= 0:
        raise ValueError("animation duration must be greater than zero; add a later keyframe")
    preview_time = _number(args.get("previewTime", 0.0), "previewTime", 0.0, MAX_DURATION_SECONDS)

    return {
        "name": name,
        "moduleName": f"Animation_{name}",
        "preset": preset,
        "looped": looped,
        "priority": priority,
        "duration": duration,
        "previewTime": min(preview_time, duration),
        "tracks": tracks,
        "keyframeCount": total_keyframes,
    }


def _fmt(number: float) -> str:
    return format(float(number), ".4f").rstrip("0").rstrip(".") or "0"


def generate_module_source(clip: dict) -> str:
    """Generate a self-contained Luau ModuleScript for a normalized clip."""
    lines = [
        "--!strict",
        f"-- {clip['moduleName']}.lua — generated by Arena Animation Workbench.",
        "-- Applies a deterministic Motor6D.Transform pose; this is not an uploaded Animation asset.",
        "local Animation = {",
        f"\tName = {json.dumps(clip['name'])},",
        f"\tLooped = {'true' if clip['looped'] else 'false'},",
        f"\tPriority = Enum.AnimationPriority.{clip['priority']},",
        f"\tDuration = {_fmt(clip['duration'])},",
        "\tTracks = {",
    ]
    for track in clip["tracks"]:
        lines.append(f"\t\t[{json.dumps(track['joint'])}] = {{")
        for key in track["keyframes"]:
            px, py, pz = (_fmt(v) for v in key["position"])
            rx, ry, rz = (_fmt(math.radians(v)) for v in key["rotation"])
            lines.extend([
                "\t\t\t{",
                f"\t\t\t\ttime = {_fmt(key['time'])},",
                f"\t\t\t\ttransform = CFrame.new({px}, {py}, {pz}) * CFrame.Angles({rx}, {ry}, {rz}),",
                "\t\t\t},",
            ])
        lines.append("\t\t},")
    lines.extend([
        "\t},",
        "}",
        "",
        "function Animation.Sample(jointName: string, timePosition: number): CFrame",
        "\tlocal track = Animation.Tracks[jointName]",
        "\tif not track or #track == 0 then",
        "\t\treturn CFrame.new()",
        "\tend",
        "\tlocal t = timePosition",
        "\tif Animation.Looped and Animation.Duration > 0 then",
        "\t\tt = t % Animation.Duration",
        "\telse",
        "\t\tt = math.clamp(t, 0, Animation.Duration)",
        "\tend",
        "\tif t <= track[1].time then",
        "\t\treturn track[1].transform",
        "\tend",
        "\tfor index = 2, #track do",
        "\t\tlocal right = track[index]",
        "\t\tif t <= right.time then",
        "\t\t\tlocal left = track[index - 1]",
        "\t\t\tlocal span = right.time - left.time",
        "\t\t\tlocal alpha = if span > 0 then (t - left.time) / span else 1",
        "\t\t\treturn left.transform:Lerp(right.transform, alpha)",
        "\t\tend",
        "\tend",
        "\treturn track[#track].transform",
        "end",
        "",
        "function Animation.Apply(rig: Model, timePosition: number)",
        "\tfor jointName in pairs(Animation.Tracks) do",
        "\t\tlocal joint = rig:FindFirstChild(jointName, true)",
        "\t\tif joint and joint:IsA(\"Motor6D\") then",
        "\t\t\tjoint.Transform = Animation.Sample(jointName, timePosition)",
        "\t\tend",
        "\tend",
        "end",
        "",
        "return Animation",
        "",
    ])
    return "\n".join(lines)


def sample_clip(clip: dict, time_position: float) -> list[dict]:
    """Linearly sample each joint track for a lightweight dashboard scrub preview."""
    t = min(max(float(time_position), 0.0), float(clip["duration"]))
    sampled = []
    for track in clip["tracks"]:
        frames = track["keyframes"]
        if t <= frames[0]["time"]:
            left = right = frames[0]
            alpha = 0.0
        elif t >= frames[-1]["time"]:
            left = right = frames[-1]
            alpha = 0.0
        else:
            left = frames[0]
            right = frames[-1]
            for index in range(1, len(frames)):
                if t <= frames[index]["time"]:
                    left, right = frames[index - 1], frames[index]
                    span = right["time"] - left["time"]
                    alpha = (t - left["time"]) / span if span > 0 else 1.0
                    break
        position = [round(a + (b - a) * alpha, 4) for a, b in zip(left["position"], right["position"], strict=True)]
        rotation = [round(a + (b - a) * alpha, 4) for a, b in zip(left["rotation"], right["rotation"], strict=True)]
        sampled.append({"joint": track["joint"], "position": position, "rotation": rotation})
    return sampled


def build_animation(args: dict) -> dict:
    """Validate input, compile the Luau module source, and return preview data."""
    clip = validate_animation_args(args)
    return {
        **clip,
        "sampledPose": sample_clip(clip, clip["previewTime"]),
        "moduleSource": generate_module_source(clip),
        "warnings": [
            "This clip targets named Motor6D joints and must be checked against the intended R6/R15/custom rig.",
            "It is a code-driven Motor6D.Transform clip, not a Roblox Animation asset uploaded to the catalog.",
        ],
    }
