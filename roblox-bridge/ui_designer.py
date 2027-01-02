"""Local UI Designer documents and the Designer to Roblox Studio compiler.

The Designer is an authoring format, not a second Studio runtime.  A document is
stored as bounded JSON below ``BRIDGE_STATE_DIR`` and is compiled to the same
instance tree accepted by ``ArenaBridge.lua``.  Logic is deliberately structured:
the browser preview and the generated LocalScript both consume the same blocks,
and arbitrary source is never accepted from a design document.

Unsupported Roblox visuals are rendered to bounded PNG images by the pure Python
rasterizer in this module.  ``send_to_studio`` builds the tree first and then uses
the existing ``import_image`` bridge job to hydrate each image layer.  Preview and
export work without a Studio peer; sending never pretends to succeed without one.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

SCHEMA = "arena-ui-designer/1"
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_LAYERS = 100
MAX_LOGIC_BLOCKS = 80
MAX_EFFECTS_PER_LAYER = 8
MAX_TEXT_CHARS = 500
MAX_SCRIPT_BYTES = 512 * 1024
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ -]{0,79}$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
LAYER_TYPES = ("Frame", "TextLabel", "TextButton", "ImageLabel", "ImageButton")
RASTER_EFFECTS = frozenset(("blur", "backgroundBlur", "innerShadow", "blendMode", "dropShadow", "glow", "gradient"))
BLEND_MODES = ("normal", "multiply", "screen", "overlay", "lighten", "darken")
ANIMATION_PRESETS = ("none", "fadeIn", "slideIn", "pulse", "typewriter", "coinShower")
TRIGGERS = ("button_pressed", "on_start", "timer")
ACTIONS = ("toggle", "show", "hide", "setText", "playAnimation", "notify", "openShop", "closeShop")
EFFECT_TYPES = ("blur", "backgroundBlur", "innerShadow", "blendMode", "dropShadow", "glow", "gradient")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _state_root() -> Path:
    raw = os.environ.get("BRIDGE_STATE_DIR")
    root = Path(raw).expanduser().resolve() if raw else Path(__file__).resolve().parent / "bridge_state"
    return root / "ui_designer"


def _document_path(document_id: str) -> Path:
    if not isinstance(document_id, str) or not ID_RE.fullmatch(document_id):
        raise ValueError("documentId must contain only letters, numbers, underscores or hyphens")
    root = _state_root().resolve()
    path = root / f"{document_id}.json"
    if path.parent != root:
        raise ValueError("documentId resolves outside the Designer workspace")
    return path


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"design document must be finite JSON: {exc}") from exc


def content_hash(document: dict) -> str:
    return hashlib.sha256(_canonical(document)).hexdigest()


def _text(value: Any, label: str, default: str = "", limit: int = MAX_TEXT_CHARS) -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label} may contain at most {limit} characters")
    return value


def _number(value: Any, label: str, low: float, high: float, default: float = 0.0) -> float:
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or result < low or result > high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}")
    return round(result, 3)


def _integer(value: Any, label: str, low: int, high: int, default: int) -> int:
    return int(_number(value, label, low, high, default))


def _boolean(value: Any, label: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _flag(value: Any, label: str, default: bool = False) -> bool:
    return _boolean(value, label, default)


def _color(value: Any, label: str, default: str) -> str:
    value = _text(value, label, default, 7)
    if not COLOR_RE.fullmatch(value):
        raise ValueError(f"{label} must be a six digit hex color such as #172033")
    return value.upper()


def _safe_id(value: Any, fallback: str) -> str:
    raw = _text(value, "id", fallback, 80)
    if not ID_RE.fullmatch(raw):
        raise ValueError(f"{fallback} must contain only letters, numbers, underscores or hyphens")
    return raw


def _safe_name(value: Any, fallback: str) -> str:
    raw = _text(value, "name", fallback, 80)
    if not NAME_RE.fullmatch(raw):
        raise ValueError(f"{fallback} must be a Roblox-safe instance name")
    return raw


def _normalize_effect(raw: Any, index: int) -> dict:
    if isinstance(raw, str):
        raw = {"type": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"effect #{index + 1} must be an object")
    kind = _text(raw.get("type") or raw.get("kind"), f"effect #{index + 1} type", "blur", 40)
    aliases = {"background-blur": "backgroundBlur", "inner-shadow": "innerShadow",
               "blend": "blendMode", "shadow": "dropShadow"}
    kind = aliases.get(kind, kind)
    if kind not in EFFECT_TYPES:
        raise ValueError(f"unsupported effect type: {kind}")
    out = {"type": kind}
    if kind == "blendMode":
        mode = _text(raw.get("value") or raw.get("mode"), "blend mode", "normal", 20).lower()
        if mode not in BLEND_MODES:
            raise ValueError(f"blend mode must be one of: {', '.join(BLEND_MODES)}")
        out["value"] = mode
    elif kind == "gradient":
        out["value"] = _color(raw.get("value") or raw.get("color"), "gradient color", "#7C3AED")
    else:
        out["value"] = _number(raw.get("value") if raw.get("value") is not None else raw.get("radius"),
                               f"{kind} value", 0, 100, 12 if kind in ("blur", "backgroundBlur") else 6)
    return out


def _normalize_animation(raw: Any) -> dict:
    if raw is None:
        raw = {"preset": "none"}
    if isinstance(raw, str):
        raw = {"preset": raw}
    if not isinstance(raw, dict):
        raise ValueError("animation must be an object or preset name")
    preset = _text(raw.get("preset") or raw.get("type"), "animation preset", "none", 30)
    if preset not in ANIMATION_PRESETS:
        raise ValueError(f"animation preset must be one of: {', '.join(ANIMATION_PRESETS)}")
    return {
        "preset": preset,
        "duration": _number(raw.get("duration"), "animation duration", 0.05, 10, 0.4),
        "delay": _number(raw.get("delay"), "animation delay", 0, 30, 0),
        "loop": _boolean(raw.get("loop"), "animation loop", preset in ("pulse", "coinShower")),
    }


def _normalize_action(raw: Any, index: int) -> dict:
    if isinstance(raw, str):
        raw = {"action": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"logic action #{index + 1} must be an object")
    if any(key in raw for key in ("source", "script", "code", "scriptSource", "luauSource", "logicSource")):
        raise ValueError("logic actions cannot contain arbitrary script source")
    action = _text(raw.get("action") or raw.get("type"), f"logic action #{index + 1}", "toggle", 30)
    aliases = {"set_text": "setText", "play_animation": "playAnimation", "open_shop": "openShop",
               "close_shop": "closeShop"}
    action = aliases.get(action, action)
    if action not in ACTIONS:
        raise ValueError(f"unsupported logic action: {action}")
    out = {"action": action}
    if action not in ("notify",):
        target = _text(raw.get("targetLayer") or raw.get("target") or raw.get("targetId"),
                       "logic target", "", 80)
        if not target:
            raise ValueError(f"{action} requires a targetLayer")
        out["target"] = target
    if action == "setText":
        value = raw.get("value") if raw.get("value") is not None else raw.get("text")
        out["value"] = _text(value, "setText value", "", 200)
    elif action == "notify":
        value = raw.get("value") if raw.get("value") is not None else raw.get("text")
        out["value"] = _text(value, "notification", "Designer action", 200)
    elif action == "playAnimation":
        value = raw.get("value") if raw.get("value") is not None else raw.get("preset")
        out["value"] = _text(value, "animation", "fadeIn", 30)
        if out["value"] not in ANIMATION_PRESETS or out["value"] == "none":
            raise ValueError("playAnimation requires a non-empty animation preset")
    elif raw.get("value") is not None:
        out["value"] = _boolean(raw.get("value"), "logic value", False)
    return out


def _normalize_block(raw: Any, index: int, default_source: str = "") -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"logic block #{index + 1} must be an object")
    if any(key in raw for key in ("script", "code", "scriptSource", "luauSource", "logicSource")):
        raise ValueError("logic blocks cannot contain arbitrary script source")
    trigger = _text(raw.get("trigger") or raw.get("event"), f"logic block #{index + 1} trigger",
                    "button_pressed", 30)
    aliases = {"click": "button_pressed", "pressed": "button_pressed", "start": "on_start"}
    trigger = aliases.get(trigger, trigger)
    if trigger not in TRIGGERS:
        raise ValueError(f"unsupported logic trigger: {trigger}")
    source = _text(raw.get("source") or raw.get("sourceLayer") or default_source,
                   "logic source", "", 80)
    if trigger == "button_pressed" and not source:
        raise ValueError("button_pressed logic requires a source button")
    actions = raw.get("actions")
    if actions is None:
        actions = [raw]
    if not isinstance(actions, list) or not actions or len(actions) > 12:
        raise ValueError("each logic block needs between 1 and 12 actions")
    normalized_actions = [_normalize_action(action, action_index) for action_index, action in enumerate(actions)]
    out = {
        "id": _safe_id(raw.get("id"), f"block_{index + 1}"),
        "trigger": trigger,
        "source": source,
        "actions": normalized_actions,
    }
    if trigger == "timer":
        out["delay"] = _number(raw.get("delay"), "timer delay", 0.1, 3600, 1)
    return out


def _normalize_layer(raw: Any, index: int, used_ids: set[str], used_names: set[str]) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"layer #{index + 1} must be an object")
    if any(key in raw for key in ("source", "script", "code", "scriptSource", "luauSource", "logicSource")):
        raise ValueError("Designer layers cannot contain arbitrary script source")
    kind = _text(raw.get("type") or raw.get("className"), f"layer #{index + 1} type", "Frame", 30)
    aliases = {"frame": "Frame", "text": "TextLabel", "label": "TextLabel", "button": "TextButton",
               "image": "ImageLabel", "imageButton": "ImageButton"}
    kind = aliases.get(kind, kind)
    if kind not in LAYER_TYPES:
        raise ValueError(f"unsupported Designer layer type: {kind}")
    layer_id = _safe_id(raw.get("id"), f"layer_{index + 1}")
    name = _safe_name(raw.get("name"), kind + str(index + 1))
    if layer_id in used_ids or name in used_names:
        raise ValueError("Designer layer ids and names must be unique")
    used_ids.add(layer_id)
    used_names.add(name)
    default_bg = {"Frame": "#172033", "TextLabel": "#00000000", "TextButton": "#2563EB",
                  "ImageLabel": "#172033", "ImageButton": "#2563EB"}[kind]
    # Transparent colors are represented by opacity, while the serialized color
    # remains a valid Roblox Color3 value.
    if default_bg == "#00000000":
        default_bg = "#172033"
    effects = raw.get("effects") or []
    if not isinstance(effects, list) or len(effects) > MAX_EFFECTS_PER_LAYER:
        raise ValueError(f"layer {layer_id} may have at most {MAX_EFFECTS_PER_LAYER} effects")
    logic = raw.get("logic") or raw.get("logicBlocks") or []
    if not isinstance(logic, list) or len(logic) > MAX_LOGIC_BLOCKS:
        raise ValueError(f"layer {layer_id} may have at most {MAX_LOGIC_BLOCKS} logic blocks")
    out = {
        "id": layer_id,
        "name": name,
        "type": kind,
        "text": _text(raw.get("text"), f"layer {layer_id} text", kind == "TextButton" and "Button" or "", 500),
        "x": _number(raw.get("x"), f"layer {layer_id} x", -2000, 4000, 24 + (index % 4) * 24),
        "y": _number(raw.get("y"), f"layer {layer_id} y", -2000, 4000, 24 + (index // 4) * 72),
        "w": _number(raw.get("w") if raw.get("w") is not None else raw.get("width"), f"layer {layer_id} width", 8, 4000, 220),
        "h": _number(raw.get("h") if raw.get("h") is not None else raw.get("height"), f"layer {layer_id} height", 8, 3000, 48),
        "background": _color(raw.get("background") or raw.get("color"), f"layer {layer_id} background", default_bg),
        "textColor": _color(raw.get("textColor"), f"layer {layer_id} text color", "#F8FAFC"),
        "fontSize": _integer(raw.get("fontSize"), f"layer {layer_id} font size", 8, 96, 18),
        "radius": _integer(raw.get("radius"), f"layer {layer_id} radius", 0, 256, 10),
        "opacity": _number(raw.get("opacity"), f"layer {layer_id} opacity", 0, 1, 1),
        "visible": _boolean(raw.get("visible"), f"layer {layer_id} visible", True),
        "effects": [_normalize_effect(effect, effect_index) for effect_index, effect in enumerate(effects)],
        "animation": _normalize_animation(raw.get("animation")),
        "logic": [_normalize_block(block, block_index, layer_id) for block_index, block in enumerate(logic)],
    }
    if kind in ("ImageLabel", "ImageButton"):
        image = _text(raw.get("image"), f"layer {layer_id} image", "", 300)
        if image:
            valid_image = (re.fullmatch(r"rbxassetid://[0-9]+", image) or
                           re.fullmatch(r"rbxasset://[A-Za-z0-9_./-]+", image))
            if not valid_image or ".." in image.split("/"):
                raise ValueError("Designer image references must be numeric rbxassetid URIs or safe rbxasset paths")
            out["image"] = image
    return out


def normalize_document(raw: Any, document_id: str = None) -> dict:
    """Validate and canonicalize a Designer document without writing it."""
    if isinstance(raw, dict) and isinstance(raw.get("document"), dict):
        raw = raw["document"]
    if not isinstance(raw, dict):
        raise ValueError("design document must be a JSON object")
    if any(key in raw for key in ("source", "script", "code", "scriptSource", "luauSource", "logicSource")):
        raise ValueError("Designer documents cannot contain arbitrary script source")
    if len(_canonical(raw)) > MAX_DOCUMENT_BYTES:
        raise ValueError(f"design document may not exceed {MAX_DOCUMENT_BYTES} bytes")
    name = _safe_name(raw.get("name") or raw.get("guiName"), "DesignerGui")
    resolved_id = _safe_id(document_id or raw.get("id"), "designer_" + uuid.uuid4().hex[:10])
    width = _integer(raw.get("width"), "document width", 320, 1920, 960)
    height = _integer(raw.get("height"), "document height", 240, 1080, 540)
    layers_raw = raw.get("layers")
    if not isinstance(layers_raw, list) or not layers_raw or len(layers_raw) > MAX_LAYERS:
        raise ValueError(f"design document needs between 1 and {MAX_LAYERS} layers")
    used_ids: set[str] = set()
    used_names: set[str] = set()
    layers = [_normalize_layer(layer, index, used_ids, used_names) for index, layer in enumerate(layers_raw)]
    blocks_raw = raw.get("logicBlocks") or []
    if not isinstance(blocks_raw, list) or len(blocks_raw) > MAX_LOGIC_BLOCKS:
        raise ValueError(f"design document may have at most {MAX_LOGIC_BLOCKS} global logic blocks")
    blocks = [_normalize_block(block, index) for index, block in enumerate(blocks_raw)]
    # Global block ids share the document namespace with layer-local blocks.
    all_block_ids = [block["id"] for block in blocks]
    for layer in layers:
        all_block_ids.extend(block["id"] for block in layer["logic"])
    if len(all_block_ids) != len(set(all_block_ids)):
        raise ValueError("logic block ids must be unique within a document")
    return {
        "schema": SCHEMA,
        "id": resolved_id,
        "name": name,
        "description": _text(raw.get("description"), "description", "", 240),
        "sourcePrompt": _text(raw.get("sourcePrompt"), "sourcePrompt", "", 500),
        "width": width,
        "height": height,
        "background": _color(raw.get("background"), "document background", "#0F172A"),
        "layers": layers,
        "logicBlocks": blocks,
        "updatedAt": _text(raw.get("updatedAt"), "updatedAt", _utc_now(), 40),
    }


def _write_document(document: dict) -> str:
    root = _state_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = _document_path(document["id"])
    payload = _canonical(document)
    if len(payload) > MAX_DOCUMENT_BYTES:
        raise ValueError("canonical design document is too large")
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, prefix=".designer-", suffix=".tmp", delete=False) as handle:
            temporary_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)
    return content_hash(document)


def load_document(document_id: str) -> dict:
    path = _document_path(document_id)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise KeyError(f"Designer document not found: {document_id}") from None
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ValueError("stored design document exceeds the size limit")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"stored design document is not valid JSON: {exc}") from exc
    return normalize_document(value, document_id)


def list_documents() -> dict:
    root = _state_root()
    documents = []
    if root.is_dir():
        for path in sorted(root.glob("*.json")):
            try:
                document = load_document(path.stem)
            except (KeyError, OSError, ValueError):
                continue
            documents.append({
                "id": document["id"], "name": document["name"],
                "updatedAt": document["updatedAt"], "layerCount": len(document["layers"]),
                "contentHash": content_hash(document),
            })
    return {"ok": True, "documents": documents, "total": len(documents)}


def save_document(raw: Any, expected_hash: str = None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("save requires a design document object")
    candidate_id = raw.get("id") or raw.get("documentId")
    if candidate_id:
        try:
            current = load_document(str(candidate_id))
        except KeyError:
            current = None
        if current is not None and expected_hash and content_hash(current) != expected_hash:
            raise ValueError("design document changed since it was loaded; reload before saving")
    document = normalize_document(raw, str(candidate_id) if candidate_id else None)
    document["updatedAt"] = _utc_now()
    digest = _write_document(document)
    return {"ok": True, "document": document, "contentHash": digest}


def delete_document(document_id: str) -> dict:
    path = _document_path(document_id)
    try:
        path.unlink()
    except FileNotFoundError:
        raise KeyError(f"Designer document not found: {document_id}") from None
    return {"ok": True, "deleted": document_id}


def _layer(layer_id: str, name: str, kind: str, x: float, y: float, w: float, h: float,
           text: str = "", **extra: Any) -> dict:
    value = {"id": layer_id, "name": name, "type": kind, "x": x, "y": y, "w": w, "h": h, "text": text}
    value.update(extra)
    return value


def layout_from_prompt(prompt: str, name: str = "DesignerGui", preset: str = None) -> dict:
    """Interpret a short screen description into an editable, deterministic draft.

    This is intentionally a local prompt interpreter, not a claim that a remote
    model was called.  It recognizes common game-screen vocabulary and produces
    ordinary editable layers that an operator can change before sending.
    """
    prompt = _text(prompt, "prompt", "", 500)
    if len(prompt.strip()) < 3:
        raise ValueError("Describe the screen in a sentence before generating a layout")
    lowered = prompt.casefold()
    if any(word in lowered for word in ("shop", "store", "buy", "inventory")):
        theme = "shop"
        title, subtitle = "SHOP", "Choose your next upgrade"
        button_text = "Open inventory"
    elif any(word in lowered for word in ("boss", "health", "combat")):
        theme = "boss"
        title, subtitle = "BOSS ENCOUNTER", "Stay sharp. Survive the arena."
        button_text = "Use ability"
    elif any(word in lowered for word in ("quest", "mission", "objective")):
        theme = "quest"
        title, subtitle = "QUEST LOG", "Your next objective is ready"
        button_text = "Track quest"
    elif any(word in lowered for word in ("login", "sign in", "menu")):
        theme = "menu"
        title, subtitle = "WELCOME BACK", "Ready when you are"
        button_text = "Play now"
    elif any(word in lowered for word in ("hud", "gameplay")):
        theme = "hud"
        title, subtitle = "PLAYER HUD", "Health 100 / 100"
        button_text = "Dash"
    else:
        theme = "panel"
        title, subtitle = "MY SCREEN", prompt[:80]
        button_text = "Continue"
    selected_preset = preset or theme
    palettes = {
        "shop": ("#111827", "#7C3AED", "#F8FAFC"),
        "boss": ("#1F0710", "#DC2626", "#FFF7ED"),
        "quest": ("#0F172A", "#0EA5E9", "#F0F9FF"),
        "menu": ("#111827", "#2563EB", "#F8FAFC"),
        "hud": ("#101820", "#16A34A", "#F0FDF4"),
        "panel": ("#111827", "#475569", "#F8FAFC"),
    }
    background, accent, foreground = palettes.get(theme, palettes["panel"])
    layers = [
        _layer("background", "Backdrop", "Frame", 0, 0, 960, 540,
               background=background, radius=0, effects=[{"type": "gradient", "value": accent}]),
        _layer("title", "Title", "TextLabel", 48, 42, 560, 58, title,
               background=background, textColor=foreground, fontSize=32, radius=0,
               animation={"preset": "fadeIn", "duration": 0.45}),
        _layer("subtitle", "Subtitle", "TextLabel", 48, 108, 650, 34, subtitle,
               background=background, textColor=foreground, fontSize=16, radius=0,
               animation={"preset": "typewriter", "duration": 0.8, "delay": 0.2}),
        _layer("card", "MainPanel", "Frame", 48, 174, 560, 220,
               background="#1E293B", textColor=foreground, radius=18,
               effects=[{"type": "innerShadow", "value": 8}, {"type": "dropShadow", "value": 12}],
               animation={"preset": "slideIn", "duration": 0.5}),
        _layer("cardTitle", "PanelTitle", "TextLabel", 72, 198, 500, 34, "READY TO PLAY",
               background="#1E293B", textColor=foreground, fontSize=20, radius=0),
        _layer("action", "ActionButton", "TextButton", 72, 286, 220, 54, button_text,
               background=accent, textColor="#FFFFFF", fontSize=18, radius=12,
               animation={"preset": "pulse", "duration": 1.2, "loop": True},
               logic=[{"id": "action_toggle", "trigger": "button_pressed", "source": "action",
                       "actions": [{"action": "toggle", "target": "card"}]}]),
        _layer("status", "StatusLabel", "TextLabel", 640, 42, 270, 42, "LIVE PREVIEW",
               background=accent, textColor="#FFFFFF", fontSize=14, radius=12,
               effects=[{"type": "glow", "value": 8}]),
    ]
    if any(word in lowered for word in ("coin", "reward", "loot")):
        layers.append(_layer("reward", "RewardLabel", "TextLabel", 640, 112, 270, 48, "COIN SHOWER",
                             background=accent, textColor="#FFFFFF", fontSize=18, radius=12,
                             animation={"preset": "coinShower", "duration": 2.5, "loop": True}))
    if selected_preset in ("glass", "blur"):
        layers[3]["effects"].append({"type": "backgroundBlur", "value": 18})
    if selected_preset in ("neon", "glow"):
        layers[3]["effects"].append({"type": "glow", "value": 14})
    return normalize_document({
        "id": "designer_" + uuid.uuid4().hex[:10], "name": name, "description": prompt[:240],
        "sourcePrompt": prompt, "width": 960, "height": 540, "background": background,
        "layers": layers,
    })


def _lua_string(value: Any) -> str:
    text = str(value)
    pieces = ['"']
    for char in text:
        code = ord(char)
        if char == "\\":
            pieces.append("\\\\")
        elif char == '"':
            pieces.append('\\"')
        elif char == "\n":
            pieces.append("\\n")
        elif char == "\r":
            pieces.append("\\r")
        elif char == "\t":
            pieces.append("\\t")
        elif code < 32 or code == 127:
            pieces.append(f"\\{code:03d}")
        else:
            pieces.append(char)
    pieces.append('"')
    return "".join(pieces)


def _color3(value: str) -> dict:
    return {"__t": "Color3", "v": value}


def _udim2(x: float, y: float, w: float, h: float) -> dict:
    return {"__t": "UDim2", "v": [0, x, 0, y]}


def _size(w: float, h: float) -> dict:
    return {"__t": "UDim2", "v": [0, w, 0, h]}


def _studio_parent(value: Any) -> str:
    parent = _text(value, "parent", "StarterGui", 200)
    if (not re.fullmatch(r"[A-Za-z0-9_ .]+", parent) or ".." in parent or
            any(not segment.strip() for segment in parent.split("."))):
        raise ValueError("parent must be a Roblox instance path")
    return parent


def _gui_wait_expression(document_name: str, parent: str) -> str:
    """Resolve a ScreenGui from PlayerGui or another game service in Luau."""
    segments = parent.split(".")
    if segments[0] in ("StarterGui", "PlayerGui"):
        expression = 'player:WaitForChild("PlayerGui")'
        segments = segments[1:]
    else:
        expression = "game:WaitForChild(" + _lua_string(segments[0]) + ")"
        segments = segments[1:]
    for segment in segments:
        expression += ":WaitForChild(" + _lua_string(segment.strip()) + ")"
    return expression + ":WaitForChild(" + _lua_string(document_name) + ")"


def requires_raster(layer: dict) -> bool:
    return any(effect.get("type") in RASTER_EFFECTS for effect in layer.get("effects", []))


def _hex_rgb(value: str) -> tuple[int, int, int]:
    return tuple(int(value[index:index + 2], 16) for index in (1, 3, 5))


def _blend_channel(base: int, source: int, mode: str) -> int:
    if mode == "multiply":
        return (base * source) // 255
    if mode == "screen":
        return 255 - ((255 - base) * (255 - source)) // 255
    if mode == "overlay":
        return (2 * base * source) // 255 if base < 128 else 255 - (2 * (255 - base) * (255 - source)) // 255
    if mode == "lighten":
        return max(base, source)
    if mode == "darken":
        return min(base, source)
    return source


def _box_blur(pixels: bytearray, width: int, height: int, radius: int) -> None:
    """Separable box blur with sliding windows, bounded to a small layer image."""
    if radius <= 0:
        return
    radius = min(radius, 12)
    source = bytes(pixels)
    temporary = bytearray(len(source))
    # Horizontal pass. Prefix sums avoid the quadratic cost of a naive blur.
    for y in range(height):
        row = y * width * 4
        for channel in range(4):
            prefix = [0] * (width + 1)
            for x in range(width):
                prefix[x + 1] = prefix[x] + source[row + x * 4 + channel]
            for x in range(width):
                left = max(0, x - radius)
                right = min(width - 1, x + radius)
                temporary[row + x * 4 + channel] = (prefix[right + 1] - prefix[left]) // (right - left + 1)
    # Vertical pass. Alpha and color channels are filtered together.
    for x in range(width):
        for channel in range(4):
            prefix = [0] * (height + 1)
            for y in range(height):
                prefix[y + 1] = prefix[y] + temporary[(y * width + x) * 4 + channel]
            for y in range(height):
                top = max(0, y - radius)
                bottom = min(height - 1, y + radius)
                pixels[(y * width + x) * 4 + channel] = (prefix[bottom + 1] - prefix[top]) // (bottom - top + 1)


def _rasterize_layer_uncached(document: dict, layer: dict) -> dict:
    """Render one effect layer to a valid PNG, returning bytes and metadata."""
    from image_pipeline import encode_png_rgba  # noqa: PLC0415 - lazy, stdlib-only runtime

    width = max(16, min(384, int(round(layer["w"]))))
    height = max(16, min(384, int(round(layer["h"]))))
    base = _hex_rgb(document["background"])
    foreground = _hex_rgb(layer["background"])
    pixels = bytearray(width * height * 4)
    radius = min(layer["radius"], width // 2, height // 2)
    blend_mode = "normal"
    for effect in layer["effects"]:
        if effect["type"] == "blendMode":
            blend_mode = effect.get("value", "normal")
    for y in range(height):
        for x in range(width):
            # Rounded rectangle coverage with a soft one-pixel edge.
            nearest_x = min(max(x, radius), width - 1 - radius)
            nearest_y = min(max(y, radius), height - 1 - radius)
            distance = math.hypot(x - nearest_x, y - nearest_y)
            inside = distance <= radius + 0.5
            if not inside:
                continue
            offset = (y * width + x) * 4
            alpha = int(255 * layer["opacity"])
            if blend_mode == "normal":
                color = foreground
            else:
                color = tuple(_blend_channel(base[channel], foreground[channel], blend_mode)
                              for channel in range(3))
            gradient = next((effect for effect in layer["effects"] if effect["type"] == "gradient"), None)
            if gradient:
                end = _hex_rgb(gradient["value"])
                amount = (x / max(1, width - 1) + y / max(1, height - 1)) / 2
                color = tuple(round(color[channel] * (1 - amount) + end[channel] * amount)
                              for channel in range(3))
            for effect in layer["effects"]:
                if effect["type"] == "innerShadow":
                    edge = min(x, y, width - 1 - x, height - 1 - y)
                    strength = max(0.0, 1.0 - edge / max(1, effect["value"]))
                    color = tuple(round(channel * (1 - strength * 0.65)) for channel in color)
            pixels[offset:offset + 4] = bytes((color[0], color[1], color[2], alpha))
    for effect in layer["effects"]:
        if effect["type"] in ("blur", "backgroundBlur"):
            _box_blur(pixels, width, height, min(12, max(1, int(effect["value"] / 3))))
    # Glow is a real raster operation, not just a reason to replace the native
    # instance.  Blur an alpha mask and composite it behind the layer so the
    # effect remains visible in Studio as well as in the offline preview.
    for effect in layer["effects"]:
        if effect["type"] != "glow" or effect["value"] <= 0:
            continue
        glow = bytearray(pixels)
        for index in range(0, len(glow), 4):
            glow[index:index + 3] = b"\x00\x00\x00"
        _box_blur(glow, width, height, min(12, max(1, int(effect["value"] / 2))))
        strength = min(100, int(effect["value"] * 5))
        glow_color = foreground
        for index in range(0, len(pixels), 4):
            foreground_alpha = pixels[index + 3]
            glow_alpha = min(255, glow[index + 3] * strength // 100)
            alpha_numerator = glow_alpha * 255 + foreground_alpha * (255 - glow_alpha)
            if alpha_numerator <= 0:
                pixels[index:index + 4] = b"\x00\x00\x00\x00"
                continue
            foreground_weight = foreground_alpha * (255 - glow_alpha)
            color = []
            for channel in range(3):
                numerator = glow_color[channel] * glow_alpha * 255 + pixels[index + channel] * foreground_weight
                color.append(min(255, numerator // alpha_numerator))
            pixels[index:index + 3] = bytes(color)
            pixels[index + 3] = min(255, (alpha_numerator + 127) // 255)
    # A drop shadow is composited behind the already rendered layer.  Keeping it
    # in the PNG is what makes the effect survive a Roblox ImageLabel.
    if any(effect["type"] == "dropShadow" for effect in layer["effects"]):
        shadow = bytearray(pixels)
        _box_blur(shadow, width, height, 5)
        combined = bytearray(width * height * 4)
        for index in range(0, len(combined), 4):
            shadow_alpha = shadow[index + 3]
            foreground_alpha = pixels[index + 3]
            combined[index:index + 3] = bytes((0, 0, 0))
            combined[index + 3] = max(shadow_alpha // 3, foreground_alpha)
            if foreground_alpha:
                combined[index:index + 3] = pixels[index:index + 3]
        pixels = combined
    png = encode_png_rgba(width, height, bytes(pixels))
    return {
        "layerId": layer["id"], "layerName": layer["name"], "width": width, "height": height,
        "bytes": len(png), "sha256": hashlib.sha256(png).hexdigest(), "png": png,
        "effects": copy.deepcopy(layer["effects"]),
    }


@lru_cache(maxsize=32)
def _rasterize_cached(background: str, layer_json: str) -> dict:
    return _rasterize_layer_uncached({"background": background}, json.loads(layer_json))


def rasterize_layer(document: dict, layer: dict) -> dict:
    # The cache key includes every visual input. A saved document edit therefore
    # cannot accidentally reuse an old PNG, and repeated preview renders stay cheap.
    key = json.dumps(layer, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _rasterize_cached(document["background"], key)


def _layer_properties(layer: dict) -> dict:
    properties = {
        "Position": _udim2(layer["x"], layer["y"], layer["w"], layer["h"]),
        "Size": _size(layer["w"], layer["h"]),
        "Visible": layer["visible"],
        "BackgroundColor3": _color3(layer["background"]),
        "BackgroundTransparency": round(1 - layer["opacity"], 4),
    }
    if layer["type"] in ("TextLabel", "TextButton"):
        properties.update({
            "Text": layer["text"], "TextColor3": _color3(layer["textColor"]),
            "TextSize": layer["fontSize"], "TextXAlignment": "Left" if layer["type"] == "TextLabel" else "Center",
            "TextYAlignment": "Center", "TextWrapped": True,
        })
    if layer["type"] == "TextLabel" and not layer["effects"]:
        properties["BackgroundTransparency"] = 1
    if layer["type"] in ("TextLabel", "TextButton"):
        properties["TextTransparency"] = round(1 - layer["opacity"], 4)
    if layer["type"] in ("TextButton", "ImageButton"):
        properties.update({"Active": True, "Selected": False, "AutoButtonColor": True})
    if layer["type"] in ("ImageLabel", "ImageButton"):
        properties.update({"ScaleType": "Fit", "Image": layer.get("image", ""), "ImageTransparency": round(1 - layer["opacity"], 4)})
    return properties


def _layer_node(document: dict, layer: dict) -> tuple[dict, dict | None]:
    rasterized = requires_raster(layer)
    kind = layer["type"]
    if rasterized:
        kind = "ImageButton" if kind in ("TextButton", "ImageButton") else "ImageLabel"
    properties = _layer_properties(layer)
    if rasterized:
        properties["Image"] = ""
        properties["BackgroundTransparency"] = 1
        if kind in ("ImageLabel", "ImageButton"):
            for property_name in ("Text", "TextColor3", "TextSize", "TextXAlignment", "TextYAlignment",
                                  "TextWrapped", "TextTransparency"):
                properties.pop(property_name, None)
    node = {
        "name": layer["name"], "className": kind, "replaceExisting": True,
        "properties": properties,
        "attributes": {
            "DesignerLayerId": layer["id"], "DesignerLayerType": layer["type"],
            "DesignerRasterized": rasterized,
        },
        "children": [],
    }
    if rasterized and layer["type"] in ("ImageLabel", "ImageButton") and layer.get("image"):
        # The effect PNG replaces the parent's Image property.  Keep the source
        # asset as a non-interactive child instead of silently losing it.
        node["children"].append({
            "name": "SourceImage", "className": "ImageLabel",
            "properties": {
                "Position": {"__t": "UDim2", "v": [0, 0, 0, 0]},
                "Size": {"__t": "UDim2", "v": [1, 0, 1, 0]},
                "BackgroundTransparency": 1, "Image": layer["image"],
                "ImageTransparency": 0, "ScaleType": "Fit", "Active": False,
                "Visible": layer["visible"],
            },
        })
    if layer["radius"] > 0 and not rasterized:
        node["children"].append({
            "name": "UICorner", "className": "UICorner",
            "properties": {"CornerRadius": {"__t": "UDim", "v": [0, layer["radius"]]}},
        })
    if rasterized and (layer["type"] == "TextLabel" or layer["text"]):
        # ImageLabel/ImageButton cannot display Text themselves.  Keep the
        # original editable text as a child instead of silently dropping it.
        label_properties = {
            "Position": {"__t": "UDim2", "v": [0, 0, 0, 0]},
            "Size": {"__t": "UDim2", "v": [1, 0, 1, 0]},
            "BackgroundTransparency": 1,
            "Visible": layer["visible"],
            "Text": layer["text"], "TextColor3": _color3(layer["textColor"]),
            "TextSize": layer["fontSize"],
            "TextXAlignment": "Left" if layer["type"] == "TextLabel" else "Center",
            "TextYAlignment": "Center", "TextWrapped": True,
            "TextTransparency": round(1 - layer["opacity"], 4),
        }
        node["children"].append({
            "name": "LabelText", "className": "TextLabel", "properties": label_properties,
        })
    raster = rasterize_layer(document, layer) if rasterized else None
    return node, raster


def build_screen_gui(document: dict, parent: str = "StarterGui") -> tuple[dict, list[dict]]:
    """Compile a document to a Studio tree and its rasterization work items."""
    document = normalize_document(document, document.get("id"))
    parent = _studio_parent(parent)
    children = []
    raster_items = []
    for layer in document["layers"]:
        node, raster = _layer_node(document, layer)
        children.append(node)
        if raster:
            raster_items.append({
                "layerId": layer["id"], "layerName": layer["name"],
                "targetPath": f"{document['name']}.{layer['name']}",
                "width": raster["width"], "height": raster["height"],
                "bytes": raster["bytes"], "sha256": raster["sha256"],
                "pngBase64": base64.b64encode(raster["png"]).decode("ascii"),
                "effects": raster["effects"],
            })
    root = {
        "name": document["name"], "className": "ScreenGui", "replaceExisting": True,
        "properties": {"ResetOnSpawn": False, "IgnoreGuiInset": False, "ZIndexBehavior": "Sibling"},
        "attributes": {"DesignerDocumentId": document["id"], "DesignerSchema": SCHEMA},
        "children": children,
    }
    logic_source = generate_logic_source(document, parent)
    if logic_source:
        root["children"].append({
            "name": "DesignerLogic", "className": "LocalScript", "source": logic_source,
        })
    return root, raster_items


def _all_blocks(document: dict) -> list[dict]:
    blocks = [dict(block) for block in document.get("logicBlocks", [])]
    for layer in document["layers"]:
        for block in layer.get("logic", []):
            blocks.append(dict(block))
    return blocks


def _layer_name(document: dict, reference: str) -> str:
    for layer in document["layers"]:
        if reference in (layer["id"], layer["name"]):
            return layer["name"]
    raise ValueError(f"logic target {reference!r} does not match a Designer layer")


def _action_table(document: dict, action: dict) -> str:
    target = _layer_name(document, action["target"]) if "target" in action else None
    fields = [f"kind={_lua_string(action['action'])}"]
    if target is not None:
        fields.append(f"target={_lua_string(target)}")
    if "value" in action:
        value = action["value"]
        fields.append(f"value={_lua_string(value) if isinstance(value, str) else str(value).lower()}")
    return "{" + ", ".join(fields) + "}"


def generate_logic_source(document: dict, parent: str = "StarterGui") -> str:
    """Generate bounded Luau for structured logic and layer animation presets."""
    document = normalize_document(document, document.get("id"))
    parent = _studio_parent(parent)
    blocks = _all_blocks(document)
    animations = [layer for layer in document["layers"]
                  if layer.get("animation", {}).get("preset", "none") != "none"]
    if not blocks and not animations:
        return ""
    lines = [
        "-- Generated by Arena UI Designer. Edit the Designer blocks, not this file.",
        "local Players = game:GetService(\"Players\")",
        "local TweenService = game:GetService(\"TweenService\")",
        "local player = Players.LocalPlayer",
        "local gui = " + _gui_wait_expression(document["name"], parent),
        "local function findLayer(name)",
        "    return gui:FindFirstChild(name, true)",
        "end",
        "local function playLayerAnimation(target, preset, duration, loop)",
        "    if not target then return end",
        "    local function tween(properties, repeatCount, reverse)",
        "        local tween = TweenService:Create(target, TweenInfo.new(duration, Enum.EasingStyle.Sine, Enum.EasingDirection.Out, repeatCount, reverse), properties)",
        "        tween:Play()",
        "    end",
        "    local repeats = loop and -1 or 0",
        "    if preset == \"fadeIn\" then",
        "        local properties: any = {}",
        "        if target:IsA(\"ImageLabel\") or target:IsA(\"ImageButton\") then",
        "            properties.ImageTransparency = target.ImageTransparency",
        "            target.ImageTransparency = 1",
        "        else",
        "            properties.BackgroundTransparency = target.BackgroundTransparency",
        "            target.BackgroundTransparency = 1",
        "        end",
        "        if target:IsA(\"TextLabel\") or target:IsA(\"TextButton\") then",
        "            properties.TextTransparency = target.TextTransparency",
        "            target.TextTransparency = 1",
        "        end",
        "        local label = target:FindFirstChild(\"LabelText\")",
        "        if label then",
        "            local labelTransparency = label.TextTransparency",
        "            label.TextTransparency = 1",
        "            local labelTween = TweenService:Create(label, TweenInfo.new(duration, Enum.EasingStyle.Sine, Enum.EasingDirection.Out, repeats, false), {TextTransparency = labelTransparency})",
        "            labelTween:Play()",
        "        end",
        "        local sourceImage = target:FindFirstChild(\"SourceImage\")",
        "        if sourceImage then",
        "            local sourceTransparency = sourceImage.ImageTransparency",
        "            sourceImage.ImageTransparency = 1",
        "            local sourceTween = TweenService:Create(sourceImage, TweenInfo.new(duration, Enum.EasingStyle.Sine, Enum.EasingDirection.Out, repeats, false), {ImageTransparency = sourceTransparency})",
        "            sourceTween:Play()",
        "        end",
        "        tween(properties, repeats, false)",
        "    elseif preset == \"slideIn\" then",
        "        local original = target.Position",
        "        target.Position = UDim2.new(original.X.Scale, original.X.Offset, original.Y.Scale, original.Y.Offset + 18)",
        "        tween({Position = original}, repeats, false)",
        "    elseif preset == \"pulse\" then",
        "        local original = target.Size",
        "        target.Size = UDim2.new(original.X.Scale * 1.035, original.X.Offset * 1.035, original.Y.Scale * 1.035, original.Y.Offset * 1.035)",
        "        tween({Size = original}, repeats, true)",
        "    elseif preset == \"coinShower\" then",
        "        local original = target.Position",
        "        target.Position = UDim2.new(original.X.Scale, original.X.Offset, original.Y.Scale, original.Y.Offset + 12)",
        "        tween({Position = original}, repeats, true)",
        "    elseif preset == \"typewriter\" then",
        "        local textTarget = target:FindFirstChild(\"LabelText\") or target",
        "        if textTarget:IsA(\"TextLabel\") or textTarget:IsA(\"TextButton\") then",
        "            local fullText = textTarget.Text",
        "            textTarget.Text = \"\"",
        "            task.spawn(function()",
        "                for index = 1, #fullText do",
        "                    textTarget.Text = string.sub(fullText, 1, index)",
        "                    task.wait(math.max(0.02, duration / #fullText))",
        "                end",
        "            end)",
        "        end",
        "    end",
        "end",
        "local function runActions(actions)",
        "    for _, action in ipairs(actions) do",
        "        local target = action.target and findLayer(action.target) or nil",
        "        if action.kind == \"notify\" then",
        "            print(\"[UI Designer] \" .. tostring(action.value))",
        "        elseif target then",
        "            if action.kind == \"toggle\" then",
        "                target.Visible = action.value == nil and not target.Visible or action.value",
        "            elseif action.kind == \"show\" then",
        "                target.Visible = true",
        "            elseif action.kind == \"hide\" then",
        "                target.Visible = false",
        "            elseif action.kind == \"setText\" then",
        "                local textTarget = target:FindFirstChild(\"LabelText\") or target",
        "                if textTarget:IsA(\"TextLabel\") or textTarget:IsA(\"TextButton\") then",
        "                    textTarget.Text = tostring(action.value)",
        "                end",
        "            elseif action.kind == \"openShop\" then",
        "                target.Visible = true",
        "            elseif action.kind == \"closeShop\" then",
        "                target.Visible = false",
        "            elseif action.kind == \"playAnimation\" then",
        "                playLayerAnimation(target, action.value, 0.35, false)",
        "            end",
        "        end",
        "    end",
        "end",
    ]
    for layer in animations:
        animation = layer["animation"]
        lines.append(
            f"task.delay({animation['delay']:g}, function() playLayerAnimation(findLayer({_lua_string(layer['name'])}), "
            f"{_lua_string(animation['preset'])}, {animation['duration']:g}, {str(animation['loop']).lower()}) end)"
        )
    by_trigger: dict[str, list[dict]] = {}
    for block in blocks:
        by_trigger.setdefault(block["trigger"], []).append(block)
    for block in by_trigger.get("on_start", []):
        actions = ", ".join(_action_table(document, action) for action in block["actions"])
        lines.append(f"runActions({{{actions}}})")
    for block in by_trigger.get("timer", []):
        actions = ", ".join(_action_table(document, action) for action in block["actions"])
        lines.append(f"task.delay({block['delay']:g}, function() runActions({{{actions}}}) end)")
    for block_index, block in enumerate(by_trigger.get("button_pressed", [])):
        source = _layer_name(document, block["source"])
        actions = ", ".join(_action_table(document, action) for action in block["actions"])
        # IDs are document identifiers, not Luau identifiers.  Hyphens are
        # valid in the schema, so never interpolate one into a variable name.
        button_var = f"button_{block_index}"
        lines.extend([
            f"local {button_var} = findLayer({_lua_string(source)})",
            f"if {button_var} and ({button_var}:IsA(\"TextButton\") or {button_var}:IsA(\"ImageButton\")) then",
            f"    {button_var}.MouseButton1Click:Connect(function() runActions({{{actions}}}) end)",
            "end",
        ])
    source = "\n".join(lines) + "\n"
    if len(source.encode("utf-8")) > MAX_SCRIPT_BYTES:
        raise ValueError("generated Designer LocalScript exceeds the size limit")
    return source


def preview_document(raw: Any, include_raster: bool = False) -> dict:
    parent = _studio_parent(raw.get("parent") if isinstance(raw, dict) else None)
    if isinstance(raw, dict) and (raw.get("document") or raw.get("layers")):
        document = normalize_document(raw, raw.get("id"))
    else:
        document = load_document(str(raw.get("documentId") or raw.get("id") or "")) if isinstance(raw, dict) else load_document(str(raw))
    tree, raster_items = build_screen_gui(document, parent)
    public_raster = []
    for item in raster_items:
        public = {key: value for key, value in item.items() if key != "pngBase64"}
        if include_raster:
            public["dataUri"] = "data:image/png;base64," + item["pngBase64"]
        public_raster.append(public)
    return {
        "ok": True, "document": document, "contentHash": content_hash(document),
        "screenGuiTree": tree, "logicSource": generate_logic_source(document, parent),
        "rasterized": public_raster, "rasterizedCount": len(public_raster),
        "previewMode": "browser", "studioPeerRequired": False,
    }


def export_document(raw: Any, format_name: str = "json", parent: str = None) -> dict:
    if parent is None and isinstance(raw, dict):
        parent = raw.get("parent")
    parent = _studio_parent(parent)
    if isinstance(raw, dict) and (raw.get("document") or raw.get("layers")):
        document = normalize_document(raw, raw.get("id"))
    else:
        document = load_document(str(raw.get("documentId") or raw.get("id") or "")) if isinstance(raw, dict) else load_document(str(raw))
    if format_name == "json":
        return {"ok": True, "format": "json", "document": document,
                "json": json.dumps(document, ensure_ascii=False, indent=2), "contentHash": content_hash(document)}
    if format_name == "luau":
        source = generate_logic_source(document, parent)
        return {"ok": True, "format": "luau", "document": document,
                "logicSource": source, "luau": source, "contentHash": content_hash(document)}
    if format_name != "html":
        raise ValueError("export format must be json, html or luau")
    return {"ok": True, "format": "html", "document": document,
            "html": document_to_html(document), "contentHash": content_hash(document)}


def document_to_html(document: dict) -> str:
    """Export a self-contained visual snapshot; the JSON export retains logic."""
    document = normalize_document(document, document.get("id"))
    parts = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>{html.escape(document['name'])}</title>",
        "<style>body{margin:0;background:#020617;color:#f8fafc;font-family:system-ui,sans-serif}"
        ".screen{position:relative;overflow:hidden;margin:0 auto;max-width:100%}"
        ".layer{position:absolute;box-sizing:border-box;overflow:hidden}"
        ".text{display:flex;align-items:center;padding:8px}"
        "</style></head><body>",
        f"<div class=\"screen\" id=\"screen\" style=\"width:{document['width']}px;height:{document['height']}px;background:{document['background']}\">",
    ]
    for layer in document["layers"]:
        style = (f"left:{layer['x']}px;top:{layer['y']}px;width:{layer['w']}px;height:{layer['h']}px;"
                 f"background:{layer['background']};color:{layer['textColor']};opacity:{layer['opacity']};"
                 f"border-radius:{layer['radius']}px;display:{'none' if not layer['visible'] else 'block'};")
        tag = "button" if layer["type"] in ("TextButton", "ImageButton") else "div"
        parts.append(f"<{tag} class=\"layer text\" data-layer-id=\"{html.escape(layer['id'], quote=True)}\" "
                     f"style=\"{html.escape(style, quote=True)}\">{html.escape(layer['text'])}</{tag}>")
    parts.append("</div><script type=\"application/json\" id=\"designer-document\">")
    payload = json.dumps(document, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    parts.append(payload)
    parts.append("</script></body></html>")
    return "".join(parts)


def _job_result(client: Any, job: dict) -> dict:
    from mcp_core import _unwrap_job  # noqa: PLC0415 - avoid a module import cycle

    return _unwrap_job(job)


def send_to_studio(client: Any, args: dict, peer_id: str = None, image_importer: Any = None) -> dict:
    """Build a reviewed document in StarterGui and hydrate rasterized layers."""
    if client is None:
        raise ValueError("a Studio bridge client is required to send a design")
    raw = args.get("document") or args
    if isinstance(raw, dict) and not (raw.get("document") or raw.get("layers")):
        document = load_document(str(raw.get("documentId") or raw.get("id") or ""))
    else:
        document = normalize_document(raw, raw.get("id") if isinstance(raw, dict) else None)
    parent = _studio_parent(args.get("parent"))
    publish_via = _text(args.get("publishVia"), "publishVia", "none", 20).lower()
    if publish_via not in ("none", "studio", "open_cloud"):
        raise ValueError("publishVia must be none, studio or open_cloud")
    health = client.health()
    if not health.get("studio_connected"):
        return {"ok": False, "reason": "no_peer", "installedInStudio": False,
                "error": "No live Studio peer is connected. Save the design and reconnect Studio."}
    from mcp_core import check_luau_source  # noqa: PLC0415 - lazy compiler preflight

    logic_source = generate_logic_source(document, parent)
    syntax = None
    if logic_source:
        syntax = check_luau_source(logic_source, "DesignerLogic.lua")
        if syntax.get("compileErrors"):
            raise ValueError("generated Designer Luau failed preflight: " + str(syntax["compileErrors"]))
        if syntax.get("undefinedGlobals"):
            raise ValueError("generated Designer Luau has undefined globals: " + str(syntax["undefinedGlobals"]))
    tree, raster_items = build_screen_gui(document, parent)
    build_job = client.submit_job("build", {"parent": parent, "tree": [tree], "select": False},
                                  note=f"ui_designer:{document['id']}", wait=60.0, dm="edit", peer_id=peer_id)
    build_result = _job_result(client, build_job)
    importer = image_importer
    if importer is None:
        from mcp_core import import_image_helper  # noqa: PLC0415 - lazy image pipeline
        importer = import_image_helper
    applied = []
    failures = []
    for item in raster_items:
        try:
            result = importer(client, {
                "base64Data": item["pngBase64"], "name": f"Designer_{document['id']}_{item['layerId']}",
                "targetPath": f"{parent}.{item['targetPath']}", "applyMode": "auto",
                "useEditableImage": True, "publishVia": publish_via,
                "saveToRepo": False,
            }, peer_id=peer_id)
            applied.append({"layerId": item["layerId"], "targetPath": f"{parent}.{item['targetPath']}",
                            "uri": result.get("uri"), "result": result})
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            failures.append({"layerId": item["layerId"], "error": str(exc)[:400]})
    return {
        "ok": not failures, "document": document, "contentHash": content_hash(document),
        "installedInStudio": True, "studioPath": f"{parent}.{document['name']}", "buildSucceeded": True,
        "build": build_result, "rasterizedCount": len(raster_items),
        "rasterizedApplied": len(applied), "rasterizationFailures": failures,
        "appliedImages": applied, "logicSource": logic_source, "luauCheck": syntax,
        "warnings": ([str(syntax.get("warnings") or [])] if syntax and syntax.get("warnings") else []) +
                    (["Rasterized layers were built but some images could not be hydrated."] if failures else []),
        "warning": "Rasterized layers were built but some images could not be hydrated." if failures else None,
    }


def handle_request(client: Any, args: dict, peer_id: str = None) -> dict:
    """REST/MCP action dispatcher for the Designer workspace."""
    if not isinstance(args, dict):
        raise ValueError("Designer request must be a JSON object")
    action = _text(args.get("action"), "action", "list", 40).lower()
    if action in ("list", "snapshot"):
        return list_documents()
    if action in ("get", "inspect"):
        document = load_document(str(args.get("documentId") or args.get("id") or ""))
        return {"ok": True, "document": document, "contentHash": content_hash(document)}
    if action in ("create", "new"):
        prompt = args.get("prompt") or args.get("description")
        if prompt:
            document = layout_from_prompt(str(prompt), str(args.get("name") or "DesignerGui"), args.get("preset"))
            return save_document(document)
        return save_document(args.get("document") or {"name": args.get("name") or "DesignerGui",
                                                       "layers": [_layer("main", "Main", "Frame", 48, 48, 400, 180, "New screen")]})
    if action in ("generate", "layout", "ai_layout"):
        document = layout_from_prompt(str(args.get("prompt") or args.get("description") or ""),
                                      str(args.get("name") or "DesignerGui"), args.get("preset"))
        if _flag(args.get("save"), "save", False):
            return save_document(document)
        return {"ok": True, "document": document, "generator": "local-prompt-layout-v1",
                "note": "Local prompt interpretation; review and edit the generated layers before sending."}
    if action in ("save", "update"):
        return save_document(args.get("document") or args, args.get("expectedHash"))
    if action in ("delete", "remove"):
        return delete_document(str(args.get("documentId") or args.get("id") or ""))
    if action in ("preview", "render"):
        include_raster = _boolean(args.get("includeRaster"), "includeRaster", False)
        return preview_document(args, include_raster)
    if action in ("export", "download"):
        return export_document(args, str(args.get("format") or "json").lower())
    if action in ("import",):
        document = args.get("document") or args.get("json")
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except json.JSONDecodeError as exc:
                raise ValueError(f"import JSON is invalid: {exc}") from exc
        if not isinstance(document, dict):
            raise ValueError("import requires a document object or JSON string")
        return save_document(document)
    if action in ("send", "send_to_studio", "studio"):
        return send_to_studio(client, args, peer_id=peer_id)
    if action in ("logic", "compile"):
        document = args.get("document") or load_document(str(args.get("documentId") or args.get("id") or ""))
        parent = _studio_parent(args.get("parent"))
        return {"ok": True, "logicSource": generate_logic_source(normalize_document(document, document.get("id")), parent)}
    raise ValueError(f"Unsupported Designer action: {action}")


#: Read-only actions for REST policy and MCP Inspector mode.
READ_ACTIONS = frozenset(("list", "snapshot", "get", "inspect", "preview", "render", "export", "download", "logic", "compile"))


def is_read_only(args: dict) -> bool:
    # Policy classifiers run before request validation.  Malformed input must
    # remain non-read-only so the normal write gate/validation path refuses it,
    # rather than escaping as an AttributeError or accidentally looking safe.
    if not isinstance(args, dict):
        return False
    raw_action = args.get("action") or "list"
    if not isinstance(raw_action, str):
        return False
    action = raw_action.strip().lower()
    if action in ("generate", "layout", "ai_layout"):
        return args.get("save") is None or args.get("save") is False
    return action in READ_ACTIONS
